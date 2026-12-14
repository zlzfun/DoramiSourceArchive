// 个人早报整页字体防跳门控(issue #367):
// 外网小带宽(约 1 Mbps)冷缓存下,Dorami Serif 按 101 片 unicode-range 各自 swap 会在数秒内逐片换字并触发
// DisplayTitle / useTitleFit 二次折行跳排;裸改 font-display: optional 又会导致跨日部分命中缓存时同一标题混排两种字体。
//
// 规则:
// 1. 按当期早报实际会渲染的衬线文本提取字体请求(Dorami Serif 600 + 按需 Dorami Latin Serif 600 / italic 400);
// 2. 内存已就绪时同步 0ms 放行思源宋体;否则最多等待 BRIEF_FONT_BUDGET_MS(默认 300ms,磁盘缓存通常 <25ms);
// 3. 超时仍未齐备时本屏早报整页锁定本地回退字体栈(.is-font-fallback,阅读全程零换字、零折行重排),
//    同时后台继续静默完成 FontFaceSet.load 把分片写入 1 年 HTTP 缓存,下次进入或切换版期即首帧直出思源宋体。

import { qualityScoreText } from './analysis.js';
import { VALUE_LANES } from './briefStats.js';
import { scoreOf } from './briefScore.js';
import { latinLang } from './readerText.js';
import { titleView } from './titleDisplay.js';

export const BRIEF_FONT_BUDGET_MS = 300;
export const SERIF_FAMILY = 'Dorami Serif';
export const LATIN_SERIF_FAMILY = 'Dorami Latin Serif';

const BASE_SERIF_CHARS = '早报本期编排';
const DEGRADED_NOTE_CHARS = '今天这一天没有命中你兴趣的新内容缺少用于补齐的非兴趣内容没有达到入选标准的内容订阅源最新更新';
const EMPTY_EDITION_CHARS = '今天这一天还没有命中你兴趣的内容默认订阅的来源你的订阅源可展示的更新';

function addChars(target, text) {
  for (const ch of String(text || '')) {
    if (!/\s/.test(ch)) target.add(ch);
  }
}

// Dorami Latin Serif(latin / latin-ext)已覆盖的拉丁与常用西文标点区间;
// lang="en" 主标题或斜体原题里若夹杂落在此区间外的汉字/全角标点,浏览器会经 unicode-range 回落到第二顺位 Dorami Serif,
// 故把这部分溢出字符一并纳入 Dorami Serif 请求集,杜绝跨族回落漏片。
function isCoveredByLatinSerif(cp) {
  return cp <= 0x02FF
    || (cp >= 0x1D00 && cp <= 0x1EFF)
    || (cp >= 0x2000 && cp <= 0x206F)
    || (cp >= 0x20A0 && cp <= 0x20C0)
    || cp === 0x2113
    || cp === 0x2122
    || cp === 0x2191
    || cp === 0x2193
    || cp === 0x2212
    || cp === 0x2215
    || (cp >= 0x2C60 && cp <= 0x2C7F)
    || (cp >= 0xA720 && cp <= 0xA7FF)
    || cp === 0xFEFF
    || cp === 0xFFFD;
}

function addLatinWithOverflow(latinSet, serifFallbackSet, text) {
  for (const ch of String(text || '')) {
    if (/\s/.test(ch)) continue;
    const cp = ch.codePointAt(0);
    if (cp != null && isCoveredByLatinSerif(cp)) latinSet.add(ch);
    else serifFallbackSet.add(ch);
  }
}

function pickHeadlineItem(items, degraded) {
  if (degraded || !items.length) return null;
  const breaking = items.find((item) => item?.selection_lane === 'breaking');
  if (breaking) return breaking;
  const news = items.filter((item) => !VALUE_LANES.has(item?.selection_lane));
  const pool = news.length > 0 ? news : items;
  let best = null;
  let bestScore = -Infinity;
  for (const item of pool) {
    const score = scoreOf(item);
    const value = score == null ? -Infinity : score;
    if (best == null || value > bestScore) {
      best = item;
      bestScore = value;
    }
  }
  return best;
}

/** 唯一标识「当前早报在当前语言偏好与版式下的字体需求面」,同键锁定不翻转、换键重新判定。 */
export function editionFontKeyOf(edition, { preferChinese = true, mobile = false } = {}) {
  if (!edition) return '';
  const id = edition.id ?? '';
  const date = edition.report_date ?? '';
  const rev = edition.revision ?? '';
  const count = Array.isArray(edition.items) ? edition.items.length : 0;
  return `${id}:${date}:${rev}:${count}:${preferChinese ? 'zh' : 'orig'}:${mobile ? 'm' : 'd'}`;
}

/**
 * 提取一期早报所有使用自托管衬线字体的字符请求。
 * 手机档仅头条保留英文原标题(.bp-orig),板块卡片不画 .bp-item-orig,按实际可见面提取避免多拉无用分片。
 */
export function collectBriefFontRequests(edition, { preferChinese = true, mobile = false } = {}) {
  if (!edition) return [];
  const items = Array.isArray(edition.items) ? edition.items : [];

  const serifChars = new Set();
  const latinRomanChars = new Set();
  const latinItalicChars = new Set();

  if (!mobile) addChars(serifChars, BASE_SERIF_CHARS);
  else addChars(serifChars, '本期编排');

  const degraded = Boolean(edition.degraded_reason);
  if (degraded) addChars(serifChars, DEGRADED_NOTE_CHARS);
  if (!items.length) addChars(serifChars, EMPTY_EDITION_CHARS);

  const headline = pickHeadlineItem(items, degraded);
  const seenSections = new Set();

  for (const item of items) {
    const section = item?.section || (degraded ? '订阅源最新更新' : '今日精选');
    if (item !== headline && !seenSections.has(section)) {
      seenSections.add(section);
      addChars(serifChars, section);
    }
    const scoreText = qualityScoreText(scoreOf(item));
    if (scoreText) addChars(serifChars, scoreText);

    const titles = titleView(item?.snapshot || {}, preferChinese);
    if (titles.title) {
      if (latinLang(titles.title) === 'en') {
        addLatinWithOverflow(latinRomanChars, serifChars, titles.title);
      } else {
        addChars(serifChars, titles.title);
      }
    }
    if (titles.orig && (!mobile || item === headline)) {
      addLatinWithOverflow(latinItalicChars, serifChars, titles.orig);
    }
  }

  const requests = [];
  if (serifChars.size > 0) {
    requests.push({
      family: SERIF_FAMILY,
      descriptor: `600 24px "${SERIF_FAMILY}"`,
      text: [...serifChars].join(''),
    });
  }
  if (latinRomanChars.size > 0) {
    requests.push({
      family: LATIN_SERIF_FAMILY,
      descriptor: `600 24px "${LATIN_SERIF_FAMILY}"`,
      text: [...latinRomanChars].join(''),
    });
  }
  if (latinItalicChars.size > 0) {
    requests.push({
      family: LATIN_SERIF_FAMILY,
      descriptor: `italic 400 16px "${LATIN_SERIF_FAMILY}"`,
      text: [...latinItalicChars].join(''),
    });
  }
  return requests;
}

/** 静态空态/错误态/生成中态仅涉及眉标与状态标题的轻量请求。 */
export function collectStaticBriefFontRequests(extraText = '') {
  const chars = new Set(BASE_SERIF_CHARS);
  addChars(chars, extraText);
  return [{
    family: SERIF_FAMILY,
    descriptor: `600 24px "${SERIF_FAMILY}"`,
    text: [...chars].join(''),
  }];
}

function registeredFamiliesOf(fontSet) {
  const families = new Set();
  if (!fontSet || typeof fontSet[Symbol.iterator] !== 'function') return families;
  for (const face of fontSet) {
    if (face?.family) {
      families.add(String(face.family).replace(/^["']|["']$/g, ''));
    }
  }
  return families;
}

/**
 * 同步校验请求涉及的所有分片是否已在内存中就绪。
 * 注意:W3C CSS Font Loading 规范规定 FontFaceSet.check 对「未注册的字体族」也返回 true,
 * 故必须先核对字体族本身已由样式表注册进 FontFaceSet,防止字体 CSS 404 或未就绪时误判。
 */
export function areBriefFontsReady(
  requests,
  fontSet = typeof document !== 'undefined' ? document.fonts : null,
) {
  if (!Array.isArray(requests) || requests.length === 0) return true;
  if (!fontSet || typeof fontSet.check !== 'function') return false;
  const families = registeredFamiliesOf(fontSet);
  for (const req of requests) {
    if (!req?.text) continue;
    if (!families.has(req.family)) return false;
    try {
      if (!fontSet.check(req.descriptor, req.text)) return false;
    } catch {
      return false;
    }
  }
  return true;
}

/** 后台静默拉取请求涉及的全部 unicode-range 分片写入浏览器缓存;永不抛未捕获拒绝。 */
export function warmBriefFonts(
  requests,
  fontSet = typeof document !== 'undefined' ? document.fonts : null,
) {
  if (!Array.isArray(requests) || requests.length === 0) return Promise.resolve(true);
  if (!fontSet || typeof fontSet.load !== 'function') return Promise.resolve(false);
  const families = registeredFamiliesOf(fontSet);
  if (requests.some((req) => req?.text && !families.has(req.family))) {
    return Promise.resolve(false);
  }
  return Promise.all(
    requests.filter((req) => req?.text).map((req) => fontSet.load(req.descriptor, req.text)),
  )
    .then(() => areBriefFontsReady(requests, fontSet))
    .catch(() => false);
}

/**
 * 在预算时间内等待早报字体齐备:
 * - 已在内存就绪 → 立即返回 'ready';
 * - 预算内加载完成(如 HTTP 磁盘缓存命中) → 返回 'ready';
 * - 超出预算或样式表缺失 → 返回 'fallback',同时已发出的 load 请求继续在后台静默填满浏览器缓存。
 */
export function settleBriefFonts(
  requests,
  {
    fontSet = typeof document !== 'undefined' ? document.fonts : null,
    budgetMs = BRIEF_FONT_BUDGET_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
  } = {},
) {
  if (areBriefFontsReady(requests, fontSet)) return Promise.resolve('ready');
  const warming = warmBriefFonts(requests, fontSet);
  if (!(budgetMs > 0)) return Promise.resolve('fallback');

  return new Promise((resolve) => {
    let done = false;
    const timer = setTimer(() => {
      if (done) return;
      done = true;
      resolve('fallback');
    }, budgetMs);

    warming.then((ok) => {
      if (done) return;
      done = true;
      clearTimer(timer);
      resolve(ok ? 'ready' : 'fallback');
    });
  });
}
