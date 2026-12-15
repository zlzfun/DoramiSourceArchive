// 滑动指示器的关键帧(issue #301 第三批):纯函数部分——首帧在旧位置、末帧落在新位置、朝目标的那条边先到。
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { GLIDE_HOSTS, liquidKeyframes, slideKeyframes } from '../src/utils/glideIndicators.js';

const parse = (kf) => {
  const m = kf.transform.match(/translate\(([-\d.]+)px, ([-\d.]+)px\) scale\(([-\d.]+), ([-\d.]+)\)/);
  return m ? { tx: +m[1], ty: +m[2], sx: +m[3], sy: +m[4] } : null;
};
// 关键帧是相对新矩形 r 的 transform(原点左上):还原出那一帧指示器的左右边
const edges = (kf, r) => { const t = parse(kf); return { left: r.x + t.tx, right: r.x + t.tx + r.w * t.sx, top: r.y + t.ty, bottom: r.y + t.ty + r.h * t.sy }; };

test('前后缘滑动:首帧就是旧矩形,末帧就是新矩形', () => {
  const p = { x: 10, y: 4, w: 60, h: 24 };
  const r = { x: 200, y: 4, w: 44, h: 24 };
  const kf = liquidKeyframes(p, r, [0.2, 0.4]);
  const first = edges(kf[0], r);
  assert.ok(Math.abs(first.left - p.x) < 0.05 && Math.abs(first.right - (p.x + p.w)) < 0.05);
  const last = edges(kf.at(-1), r);
  assert.ok(Math.abs(last.left - r.x) < 0.05 && Math.abs(last.right - (r.x + r.w)) < 0.05);
  assert.equal(kf.length, 29);
});

test('前后缘滑动:往右走时右边先到、左边后跟(中途被拉长),往左走反过来', () => {
  const p = { x: 10, y: 0, w: 60, h: 24 };
  const r = { x: 200, y: 0, w: 60, h: 24 };
  const right = liquidKeyframes(p, r, [0.2, 0.4]);
  const mid = edges(right[4], r);   // 约 80ms:前缘已走过大半,后缘才起步
  const lead = (mid.right - (p.x + p.w)) / (r.x + r.w - (p.x + p.w));
  const trail = (mid.left - p.x) / (r.x - p.x);
  assert.ok(lead > trail + 0.2, `前缘 ${lead.toFixed(2)} 应明显领先后缘 ${trail.toFixed(2)}`);
  assert.ok(mid.right - mid.left > p.w + 20, '中途被拉长');
  const left = liquidKeyframes(r, p, [0.2, 0.4]);
  const back = edges(left[4], p);
  const leadL = (r.x - back.left) / (r.x - p.x);
  const trailL = (r.x + r.w - back.right) / (r.x - p.x);
  assert.ok(leadL > trailL + 0.2, '往左走时左边先到');
});

test('前后缘滑动:纵向同理(导轨、来源栏);宽度不被压成 0', () => {
  const p = { x: 6, y: 60, w: 52, h: 46 };
  const r = { x: 6, y: 260, w: 52, h: 46 };
  const kf = liquidKeyframes(p, r, [0.34, 0.42]);
  const mid = edges(kf[8], r);
  assert.ok(mid.bottom - mid.top > p.h + 10);
  assert.ok(kf.every((k) => parse(k).sx >= 0.05 && parse(k).sy >= 0.05));
});

test('整块滑动(列表选中块):两帧,从旧位置到原位,不带中途拉伸', () => {
  const kf = slideKeyframes({ x: 0, y: 100, w: 360, h: 80 }, { x: 0, y: 300, w: 360, h: 104 });
  assert.equal(kf.length, 2);
  assert.deepEqual(parse(kf[0]), { tx: 0, ty: -200, sx: 1, sy: +(80 / 104).toFixed(4) });
  assert.equal(kf[1].transform, 'none');
});

test('宿主表:每个宿主都有选中项选择器、滑法与外观;滚动容器标了 scroll,导轨标了 front', () => {
  assert.ok(GLIDE_HOSTS.length >= 9);
  for (const h of GLIDE_HOSTS) {
    assert.ok(h.host && h.item, JSON.stringify(h));
    assert.ok(['near', 'far', 'row'].includes(h.kind));
    assert.ok(['seg', 'select', 'line'].includes(h.look));
  }
  assert.ok(GLIDE_HOSTS.filter((h) => h.scroll).every((h) => /scroll/.test(h.host)));
  assert.equal(GLIDE_HOSTS.find((h) => h.host === '.reader-vrail').front, true);
});

// ── 宿主内容换了尺寸却没有 DOM 变化时重摆(issue #373)──
// 列表行带 content-visibility: auto,刚挂上时量到的是占位高度,浏览器随后才按真实高度排好:不改 DOM、不改外壳尺寸。
// 用一份最小的假 DOM 走 mountGlideIndicators:只实现它碰到的那几个接口,选择器按表查,不做解析。
class FakeEl {
  constructor(cls = '', rect = { x: 0, y: 0, w: 0, h: 0 }) {
    this.nodeType = 1;
    this.cls = new Set(cls.split(' ').filter(Boolean));
    this.classList = { contains: (c) => this.cls.has(c), add: (c) => this.cls.add(c), remove: (c) => this.cls.delete(c) };
    this.children = [];
    this.parentElement = null;
    this.rect = rect;
    this.style = {};
    this.clientLeft = 0; this.clientTop = 0; this.scrollLeft = 0; this.scrollTop = 0;
  }
  set className(v) { this.cls = new Set(v.split(' ').filter(Boolean)); }
  get isConnected() { return this.connected ?? (this.parentElement ? this.parentElement.isConnected : false); }
  getBoundingClientRect() { return { left: this.rect.x, top: this.rect.y, width: this.rect.w, height: this.rect.h }; }
  getClientRects() { return [this.getBoundingClientRect()]; }
  getAnimations() { return []; }
  setAttribute() {}
  appendChild(c) { c.parentElement = this; this.children.push(c); return c; }
  prepend(c) { c.parentElement = this; this.children.unshift(c); }
  replaceChild(next, prev) { this.children[this.children.indexOf(prev)] = next; next.parentElement = this; prev.parentElement = null; }
  remove() { const p = this.parentElement; if (p) p.children.splice(p.children.indexOf(this), 1); this.parentElement = null; }
}

function fakeReader() {
  const saved = {
    document: globalThis.document, getComputedStyle: globalThis.getComputedStyle, MutationObserver: globalThis.MutationObserver,
    ResizeObserver: globalThis.ResizeObserver, requestAnimationFrame: globalThis.requestAnimationFrame, cancelAnimationFrame: globalThis.cancelAnimationFrame,
  };
  const mos = [];
  const ros = [];
  let frames = [];
  globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
  globalThis.cancelAnimationFrame = () => { frames = []; };
  const nextFrame = () => { const run = frames; frames = []; for (const fn of run) fn(); };
  globalThis.document = { createElement: () => new FakeEl() };
  globalThis.getComputedStyle = () => ({ borderRadius: '8px' });
  globalThis.MutationObserver = class { constructor(cb) { this.cb = cb; mos.push(this); } observe() {} disconnect() { this.off = true; } };
  globalThis.ResizeObserver = class {
    constructor(cb) { this.cb = cb; this.seen = new Set(); ros.push(this); }
    observe(el) { this.seen.add(el); }
    unobserve(el) { this.seen.delete(el); }
    disconnect() { this.seen.clear(); this.off = true; }
  };
  const root = new FakeEl('reader-shell');
  root.connected = true;
  const host = new FakeEl('reader-list-scroll', { x: 0, y: 0, w: 320, h: 600 });
  // 刚挂上:选中行和它上面的行都还是占位高度,量到 top 245 / 高 130
  const row = new FakeEl('reader-entry is-active', { x: 6, y: 245, w: 308, h: 130 });
  let wrap = new FakeEl('reader-list-enter', { x: 6, y: 0, w: 308, h: 2000 });
  wrap.appendChild(row);
  host.appendChild(wrap);
  root.appendChild(host);
  root.querySelectorAll = (sel) => (sel === '.reader-list-scroll' ? [host] : []);
  host.querySelector = (sel) => (sel === '.reader-entry.is-active' && row.parentElement?.parentElement === host ? row : null);
  host.closest = (sel) => (sel.includes('.reader-list-scroll') ? host : null);
  const ind = () => host.children.find((n) => n.classList.contains('reader-ind'));
  const contentRo = () => ros.find((ro) => [...ro.seen].some((el) => el !== root));
  const remountWrap = () => {
    const next = new FakeEl('reader-list-enter', { x: 6, y: 0, w: 308, h: 2000 });
    row.remove();
    next.appendChild(row);
    host.replaceChild(next, wrap);
    const prev = wrap;
    wrap = next;
    mos[0].cb([{ type: 'childList', target: host, addedNodes: [next], removedNodes: [prev] }]);
    return prev;
  };
  const restore = () => { for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete globalThis[k]; else globalThis[k] = v; } };
  return { root, host, row, ind, ros, contentRo, wrap: () => wrap, remountWrap, nextFrame, pending: () => frames.length, restore };
}

test('#373 列表刚挂上(按占位高度量的):盯上的宿主内容头一回报尺寸时当场按真实高度重摆,不等下一帧', async () => {
  const { mountGlideIndicators } = await import('../src/utils/glideIndicators.js');
  const f = fakeReader();
  try {
    const unmount = mountGlideIndicators(f.root);
    assert.equal(f.ind().style.top, '245.00px');
    assert.equal(f.ind().style.height, '130.00px');
    // 盯的是宿主的直接子元素(列表的 .reader-list-enter),不盯指示器自己
    const ro = f.contentRo();
    assert.ok(ro, '应有一只 ResizeObserver 盯着宿主内容');
    assert.ok(ro.seen.has(f.wrap()));
    assert.ok(!ro.seen.has(f.ind()));
    // 浏览器把屏幕内的行按真实高度排好(选中行上移、变矮),随后报盯上以来的第一次尺寸:当场重摆
    f.row.rect = { x: 6, y: 174, w: 308, h: 102 };
    ro.cb([{ target: f.wrap() }]);
    assert.equal(f.ind().style.top, '174.00px');
    assert.equal(f.ind().style.height, '102.00px');
    assert.equal(f.pending(), 0);
    unmount();
    assert.equal(ro.off, true);
    assert.equal(f.ind(), undefined);
  } finally {
    f.restore();
  }
});

test('#373 盯着的宿主内容后来变了尺寸(往上翻时行头一回排版):推到下一帧再量,不在回调里读布局', async () => {
  const { mountGlideIndicators } = await import('../src/utils/glideIndicators.js');
  const f = fakeReader();
  try {
    const unmount = mountGlideIndicators(f.root);
    const ro = f.contentRo();
    ro.cb([{ target: f.wrap() }]);              // 盯上以来的第一次
    f.row.rect = { x: 6, y: 520, w: 308, h: 102 };
    ro.cb([{ target: f.wrap() }]);              // 之后的变化:这一刻不动
    assert.equal(f.ind().style.top, '245.00px');
    ro.cb([{ target: f.wrap() }]);              // 同一帧里再报一次,也只排一次
    assert.equal(f.pending(), 1);
    f.nextFrame();
    assert.equal(f.ind().style.top, '520.00px');
    // 卸载时没跑的那一帧一并撤掉
    f.row.rect = { x: 6, y: 600, w: 308, h: 102 };
    ro.cb([{ target: f.wrap() }]);
    unmount();
    assert.equal(f.pending(), 0);
  } finally {
    f.restore();
  }
});

test('#373 列表整块重挂(换源 / 换筛选时 .reader-list-enter 换了一个):旧的不再盯、新的接着盯;选中项消失时整宿主不再盯', async () => {
  const { mountGlideIndicators } = await import('../src/utils/glideIndicators.js');
  const f = fakeReader();
  try {
    const unmount = mountGlideIndicators(f.root);
    const ro = f.contentRo();
    const prev = f.remountWrap();
    assert.ok(!ro.seen.has(prev), '换下来的旧列表不再盯');
    assert.ok(ro.seen.has(f.wrap()), '新挂上的列表接着盯');
    // 选中项没了(打开的文章不在这份列表里):指示器撤掉,宿主里的东西也不再盯
    f.row.remove();
    ro.cb([{ target: f.wrap() }]);
    f.nextFrame();
    assert.equal(f.ind(), undefined);
    assert.equal(ro.seen.size, 0);
    unmount();
  } finally {
    f.restore();
  }
});
