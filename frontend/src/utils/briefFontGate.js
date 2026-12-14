// 个人早报整页字体防跳门控(issue #367):
// 外网小带宽(约 1 Mbps)冷缓存下,Dorami Serif 按 unicode-range 分片各自 swap 会在数秒内逐片换字并触发
// DisplayTitle / useTitleFit 二次折行跳排;裸改 font-display: optional 又会导致跨日部分命中缓存时同一标题混排两种字体。
//
// 规则:
// 1. 按当期早报实际会渲染的衬线文本提取字体请求(Dorami Serif 600 + 按需 Dorami Latin Serif 600 / italic 400);
// 2. 内存已就绪时同步 0ms 放行思源宋体;否则所有首次上屏的新键统一走 BRIEF_FONT_BUDGET_MS(默认 300ms,磁盘缓存通常 <25ms);
// 3. 超时仍未齐备时本屏早报整页锁定本地回退字体栈(.is-font-fallback,阅读全程零换字、零折行重排),
//    同时后台继续静默完成 FontFaceSet.load 把分片写入 1 年 HTTP 缓存,下次进入或切换版期即首帧直出思源宋体;
// 4. 已锁定思源宋体的同一版面在后台轮询补入 title_zh 时,未就绪的新译题先暂扣为原已就绪标题,待后台分片到位后再整条换上。

import { qualityScoreText } from './analysis.js';
import { briefSelectionCounts, VALUE_LANES } from './briefStats.js';
import { scoreOf } from './briefScore.js';
import { latinLang } from './readerText.js';
import { titleView } from './titleDisplay.js';

export const BRIEF_FONT_BUDGET_MS = 300;
export const SERIF_FAMILY = 'Dorami Serif';
export const LATIN_SERIF_FAMILY = 'Dorami Latin Serif';

// 由仓内 frontend/public/fonts/dorami-latin-v1/dorami-latin-{600,400i}-{latin,latin-ext}.woff2 的实际 cmap
// 与 dorami-latin.css 声明的 unicode-range 求交生成的精确有效覆盖表(共 85 段、506 个码位;正体 600 与斜体 400 完全一致)。
// 任何不在此表内的字符(如越南语 ệ U+1EC7、汉字、全角标点与全角空格 U+3000)在浏览器中都会经 CSS unicode-range
// 回落到第二顺位 Dorami Serif,门禁据此把它们精确分流至 Dorami Serif 请求集(Codex R1 F4)。
export const LATIN_SERIF_RANGES = [
  [0x0020, 0x007E], [0x00A0, 0x012B], [0x012E, 0x0131], [0x0134, 0x0165], [0x0168, 0x017F], [0x018F, 0x018F],
  [0x0192, 0x0192], [0x01A0, 0x01A1], [0x01AF, 0x01B0], [0x01CD, 0x01DC], [0x01E6, 0x01E7], [0x01F8, 0x01F9],
  [0x0218, 0x021B], [0x0237, 0x0237], [0x0251, 0x0251], [0x0259, 0x0259], [0x0261, 0x0261], [0x02B0, 0x02B0],
  [0x02B2, 0x02B3], [0x02B7, 0x02B8], [0x02BB, 0x02BC], [0x02BE, 0x02BF], [0x02C6, 0x02CC], [0x02DA, 0x02DA],
  [0x02DC, 0x02DD], [0x02E1, 0x02E3], [0x0304, 0x0304], [0x0308, 0x0308], [0x0329, 0x0329], [0x1D43, 0x1D43],
  [0x1D47, 0x1D49], [0x1D4D, 0x1D4D], [0x1D4F, 0x1D50], [0x1D52, 0x1D52], [0x1D56, 0x1D58], [0x1D5B, 0x1D5B],
  [0x1D9C, 0x1D9C], [0x1DA0, 0x1DA0], [0x1DBB, 0x1DBB], [0x1E0C, 0x1E0F], [0x1E20, 0x1E21], [0x1E24, 0x1E25],
  [0x1E2A, 0x1E2B], [0x1E36, 0x1E3B], [0x1E3E, 0x1E3F], [0x1E42, 0x1E49], [0x1E5A, 0x1E63], [0x1E6C, 0x1E6F],
  [0x1E80, 0x1E85], [0x1E8E, 0x1E8F], [0x1E92, 0x1E93], [0x1E97, 0x1E97], [0x1E9E, 0x1E9E], [0x1EF2, 0x1EF9],
  [0x2002, 0x2007], [0x2009, 0x200B], [0x2010, 0x2010], [0x2012, 0x2015], [0x2018, 0x201A], [0x201C, 0x201E],
  [0x2020, 0x2022], [0x2025, 0x2026], [0x202F, 0x2030], [0x2032, 0x2033], [0x2039, 0x203A], [0x203C, 0x203C],
  [0x2044, 0x2044], [0x2047, 0x2049], [0x20A1, 0x20A1], [0x20A4, 0x20A4], [0x20A6, 0x20A7], [0x20A9, 0x20A9],
  [0x20AB, 0x20AC], [0x20AE, 0x20AE], [0x20B1, 0x20B2], [0x20B4, 0x20B5], [0x20B8, 0x20BA], [0x20BD, 0x20BD],
  [0x20BF, 0x20BF], [0x2113, 0x2113], [0x2122, 0x2122], [0x2191, 0x2191], [0x2193, 0x2193], [0x2212, 0x2212],
  [0x2215, 0x2215],
];

export function isCoveredByLatinSerif(cp) {
  if (cp == null || cp < 0x0020 || cp > 0x2215) return false;
  let lo = 0;
  let hi = LATIN_SERIF_RANGES.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const [start, end] = LATIN_SERIF_RANGES[mid];
    if (cp < start) hi = mid - 1;
    else if (cp > end) lo = mid + 1;
    else return true;
  }
  return false;
}

function isControlCodepoint(cp) {
  return cp == null || cp <= 0x1F || cp === 0x7F;
}

// 仅剔除不参与排版的 ASCII 控制字符(\n / \r / \t 等),保留 U+0020 / U+00A0 / U+3000(全角空格)等有字宽的空白字符(Codex R1 F4)。
function addChars(target, text) {
  for (const ch of String(text || '')) {
    const cp = ch.codePointAt(0);
    if (!isControlCodepoint(cp)) target.add(ch);
  }
}

function addLatinWithOverflow(latinSet, serifFallbackSet, text) {
  for (const ch of String(text || '')) {
    const cp = ch.codePointAt(0);
    if (isControlCodepoint(cp)) continue;
    if (isCoveredByLatinSerif(cp)) latinSet.add(ch);
    else serifFallbackSet.add(ch);
  }
}

function collectItemTitleChars(item, { preferChinese = true, showOrig = true }, serifChars, latinRomanChars, latinItalicChars) {
  const titles = titleView(item?.snapshot || {}, preferChinese);
  if (titles.title) {
    if (latinLang(titles.title) === 'en') {
      addLatinWithOverflow(latinRomanChars, serifChars, titles.title);
    } else {
      addChars(serifChars, titles.title);
    }
  }
  if (titles.orig && showOrig && !item?.hideOrig) {
    addLatinWithOverflow(latinItalicChars, serifChars, titles.orig);
  }
}

function buildFontRequestList(serifChars, latinRomanChars, latinItalicChars) {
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

/**
 * 早报分组、板块内按分数降序补排与头条抽取(页面渲染与字体门禁共用单一事实来源,Codex R1 F8)。
 */
export function groupBriefEdition(edition) {
  if (!edition) return { grouped: [], headline: null, acts: [], headSection: '' };
  const degraded = Boolean(edition.degraded_reason);
  const grouped = [];
  for (const item of (edition.items || [])) {
    if (!item) continue;
    const key = item.section || (degraded ? '订阅源最新更新' : '今日精选');
    const current = grouped.find((group) => group.key === key);
    if (current) current.items.push(item);
    else grouped.push({ key, items: [item] });
  }
  for (const group of grouped) {
    group.items = group.items
      .map((item, index) => ({ item, index, score: scoreOf(item) }))
      .sort((a, b) => {
        if (a.score == null && b.score == null) return a.index - b.index;
        if (a.score == null) return 1;
        if (b.score == null) return -1;
        return (b.score - a.score) || (a.index - b.index);
      })
      .map((entry) => entry.item);
  }

  let headline = null;
  if (!degraded && grouped.length > 0) {
    const all = grouped.flatMap((group) => group.items);
    const breaking = all.find((item) => item.selection_lane === 'breaking');
    if (breaking) {
      headline = breaking;
    } else {
      const news = all.filter((item) => !VALUE_LANES.has(item.selection_lane));
      const pool = news.length > 0 ? news : all;
      let bestScore = -Infinity;
      for (const item of pool) {
        const score = scoreOf(item);
        const value = score == null ? -Infinity : score;
        if (headline == null || value > bestScore) {
          headline = item;
          bestScore = value;
        }
      }
    }
  }

  const acts = grouped
    .map((group) => ({ ...group, items: group.items.filter((item) => item !== headline) }))
    .filter((group) => group.items.length > 0);
  const headSection = headline ? (grouped.find((group) => group.items.includes(headline))?.key || '') : '';
  return { grouped, headline, acts, headSection };
}

/** 零条目终态早报的海报说明标题(JSX 与字体门禁共用,避免多拉未显示文案分片,Codex R1 F5)。 */
export function emptyEditionTitleOf({ interestOnly = false, isToday = true, guest = false } = {}) {
  if (interestOnly) return isToday ? '今天还没有命中你兴趣的内容' : '这一天没有命中你兴趣的内容';
  if (isToday) return guest ? '默认订阅的来源今天还没有可展示的更新' : '你的订阅源今天还没有可展示的更新';
  return '这一天的订阅源没有可展示的更新';
}

/** 非空降级早报(不设头条)的海报说明标题(JSX 与字体门禁共用,Codex R1 F5)。 */
export function degradedHeadlineTitleOf({ interestOnly = false, ratioUnfillable = false, isToday = true } = {}) {
  const dayWord = isToday ? '今天' : '这一天';
  const reason = interestOnly
    ? '没有命中你兴趣的新内容'
    : ratioUnfillable
      ? '缺少用于补齐的非兴趣内容'
      : '没有达到入选标准的内容';
  return `${dayWord}${reason}`;
}

/**
 * 海报显示形态与静态标题的单一优先级判定(严格对齐 JSX 分支顺序,Codex R1/R2 F5):
 * 保证 loading → 今日错误 → 空订阅 → 编排中 → 往期详情加载骨架 → 往期错误 → 失败 → 无早报 → 正式版面
 * 在骨架屏判断与文案提取之间绝不漂移(如恢复今日旧版次时若今日请求已报错,错误块与重试按钮不被在途详情骨架屏遮挡)。
 */
export function resolveBriefPosterState({
  loading = false,
  detailLoading = false,
  error = '',
  isToday = true,
  todayStatus = '',
  live = false,
  usesToday = true,
  detailError = '',
  status = '',
  hasEdition = false,
} = {}) {
  if (loading) return { kind: 'skeleton', staticTitle: '' };
  if (error && isToday) return { kind: 'static', staticTitle: error };
  if (isToday && todayStatus === 'empty_subscriptions') {
    return { kind: 'static', staticTitle: '还没有订阅来源，也没有设置兴趣' };
  }
  if (live) return { kind: 'static', staticTitle: '早报编排中…' };
  if (detailLoading) return { kind: 'skeleton', staticTitle: '' };
  if (!usesToday && detailError) return { kind: 'static', staticTitle: detailError };
  if (status === 'failed') {
    return { kind: 'static', staticTitle: isToday ? '今日早报没有完成' : '这一版没有完成' };
  }
  if (!hasEdition) return { kind: 'static', staticTitle: '这一天没有早报' };
  return { kind: 'edition', staticTitle: '' };
}

export function resolveBriefStaticTitle(args = {}) {
  return resolveBriefPosterState(args).staticTitle;
}

export function sameBriefEdition(a, b) {
  if (!a || !b) return false;
  return (a.id ?? '') === (b.id ?? '')
    && (a.report_date ?? '') === (b.report_date ?? '')
    && (a.revision ?? '') === (b.revision ?? '');
}

/**
 * 唯一标识「当前阅读会话下的早报版期 + 语言偏好 + 版式」锁键(Codex R1 F1):
 * 不含条目数与译题内容——同版因来源可见性删项时保持既有回退锁不翻转,同版后台补入译题时保持既有思源宋体锁并由
 * projectReadyBriefEdition 按分片就绪态放行新译题。
 */
export function editionFontKeyOf(edition, { preferChinese = true, mobile = false, guest = false } = {}) {
  if (!edition) return '';
  const id = edition.id ?? '';
  const date = edition.report_date ?? '';
  const rev = edition.revision ?? '';
  return `${id}:${date}:${rev}:${preferChinese ? 'zh' : 'orig'}:${mobile ? 'm' : 'd'}${guest ? ':g' : ''}`;
}

/**
 * 提取一期早报所有使用自托管衬线字体的字符请求。
 * 手机档仅头条保留英文原标题(.bp-orig),板块卡片不画 .bp-item-orig;空版与降级版只提取当屏真正显示的那一句说明。
 */
export function collectBriefFontRequests(
  edition,
  { preferChinese = true, mobile = false, isToday = true, guest = false } = {},
) {
  if (!edition) return [];
  const serifChars = new Set();
  const latinRomanChars = new Set();
  const latinItalicChars = new Set();

  if (!mobile) addChars(serifChars, '早报');
  addChars(serifChars, '本期编排');

  const { grouped, headline, acts } = groupBriefEdition(edition);
  const { interestOnly, ratioUnfillable } = briefSelectionCounts(edition);

  if (grouped.length === 0) {
    addChars(serifChars, emptyEditionTitleOf({ interestOnly, isToday, guest }));
    return buildFontRequestList(serifChars, latinRomanChars, latinItalicChars);
  }

  if (!headline) {
    addChars(serifChars, degradedHeadlineTitleOf({ interestOnly, ratioUnfillable, isToday }));
  }

  for (const group of acts) {
    addChars(serifChars, group.key);
  }

  const visibleItems = [...(headline ? [headline] : []), ...acts.flatMap((group) => group.items)];
  for (const item of visibleItems) {
    const scoreText = qualityScoreText(scoreOf(item));
    if (scoreText) addChars(serifChars, scoreText);
    collectItemTitleChars(
      item,
      { preferChinese, showOrig: !mobile || item === headline },
      serifChars,
      latinRomanChars,
      latinItalicChars,
    );
  }

  return buildFontRequestList(serifChars, latinRomanChars, latinItalicChars);
}

/** 静态空态/错误态/生成中态仅涉及眉标、页尾编排头(有往期时)与当前那一句状态标题的轻量请求。 */
export function collectStaticBriefFontRequests(stateTitle = '', { mobile = false, showCredits = false } = {}) {
  const chars = new Set();
  if (!mobile) addChars(chars, '早报');
  if (showCredits) addChars(chars, '本期编排');
  addChars(chars, stateTitle);
  if (chars.size === 0) return [];
  return [{
    family: SERIF_FAMILY,
    descriptor: `600 24px "${SERIF_FAMILY}"`,
    text: [...chars].join(''),
  }];
}

function itemIdentityOf(item) {
  if (!item) return '';
  if (item.id != null) return `id:${item.id}`;
  return `ap:${item.article_id ?? ''}:${item.position ?? ''}`;
}

function collectSingleItemTitleRequests(item, { preferChinese = true, showOrig = true } = {}) {
  const serifChars = new Set();
  const latinRomanChars = new Set();
  const latinItalicChars = new Set();
  collectItemTitleChars(item, { preferChinese, showOrig }, serifChars, latinRomanChars, latinItalicChars);
  return buildFontRequestList(serifChars, latinRomanChars, latinItalicChars);
}

/**
 * 同版已锁思源宋体(fallback === false)期间后台补入 title_zh 或移动档删头条后新头条首次露出斜体原题时的防跳投影(Codex R1/R2 F1):
 * - 新增/变更了 title_zh 且分片未就绪 → 暂扣为上一帧已就绪的 title_zh;
 * - 手机端原头条被移除、已有译题的板块条目升为新头条首次需要渲染 .bp-orig 斜体而斜体分片尚未就绪 → 保留已就绪中文主标题并挂 hideOrig: true
 *   暂缓渲染斜体副题,待后台 warmBriefFonts 拉齐分片后自动放行完整新版。
 */
export function projectReadyBriefEdition(
  prevEdition,
  nextEdition,
  {
    preferChinese = true,
    mobile = false,
    fontSet = typeof document !== 'undefined' ? document.fonts : null,
  } = {},
) {
  if (!preferChinese || !prevEdition || !nextEdition || !sameBriefEdition(prevEdition, nextEdition)) {
    return nextEdition;
  }
  const nextItems = nextEdition.items;
  if (!Array.isArray(nextItems) || nextItems.length === 0) return nextEdition;

  const prevByKey = new Map();
  for (const prevItem of (prevEdition.items || [])) {
    const key = itemIdentityOf(prevItem);
    if (key) prevByKey.set(key, prevItem);
  }

  const { headline: prevHeadline } = groupBriefEdition(prevEdition);
  const { headline: nextHeadline } = groupBriefEdition(nextEdition);
  const prevHeadlineKey = itemIdentityOf(prevHeadline);

  let changed = false;
  const projectedItems = nextItems.map((item) => {
    const key = itemIdentityOf(item);
    const prevItem = key ? prevByKey.get(key) : null;
    const prevZh = prevItem?.snapshot?.title_zh ?? null;
    const nextZh = item?.snapshot?.title_zh ?? null;
    const prevShowOrig = Boolean(prevItem)
      && !prevItem.hideOrig
      && (!mobile || (Boolean(prevHeadlineKey) && key === prevHeadlineKey));
    const nextShowOrig = !mobile || item === nextHeadline;
    const nextTitles = titleView(item?.snapshot || {}, true);
    const newlyShowsOrig = !prevShowOrig && nextShowOrig && Boolean(nextTitles.orig);

    if (!nextZh && !newlyShowsOrig) return item;
    if (prevItem && prevZh === nextZh && !newlyShowsOrig) return item;

    const fullItemReqs = collectSingleItemTitleRequests(
      item?.hideOrig ? { ...item, hideOrig: false } : item,
      { preferChinese: true, showOrig: nextShowOrig },
    );
    if (areBriefFontsReady(fullItemReqs, fontSet)) {
      if (!item?.hideOrig) return item;
      changed = true;
      return { ...item, hideOrig: false };
    }

    // 主标题本身已就绪(如手机端已有译题的板块条目升为新头条),仅新露出的斜体原题未就绪:保住主标题、暂隐斜体原题
    const candidateWithPrevZh = prevZh === nextZh
      ? item
      : { ...item, snapshot: { ...item.snapshot, title_zh: prevZh } };
    const candidateTitles = titleView(candidateWithPrevZh?.snapshot || {}, true);
    if (candidateTitles.orig && nextShowOrig && !prevShowOrig) {
      const mainOnlyReqs = collectSingleItemTitleRequests(candidateWithPrevZh, {
        preferChinese: true,
        showOrig: false,
      });
      if (areBriefFontsReady(mainOnlyReqs, fontSet)) {
        changed = true;
        return { ...candidateWithPrevZh, hideOrig: true };
      }
    }

    if (prevZh !== nextZh) {
      changed = true;
      return candidateWithPrevZh;
    }
    return item;
  });

  return changed ? { ...nextEdition, items: projectedItems } : nextEdition;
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

export function areBriefFontFamiliesRegistered(
  requests,
  fontSet = typeof document !== 'undefined' ? document.fonts : null,
) {
  if (!Array.isArray(requests) || requests.length === 0) return true;
  const families = registeredFamiliesOf(fontSet);
  for (const req of requests) {
    if (req?.text && !families.has(req.family)) return false;
  }
  return true;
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

/**
 * 后台静默拉取请求涉及的全部 unicode-range 分片写入浏览器缓存;永不抛未捕获拒绝。
 * 若个别字体族样式表缺失,仍继续预热其余已注册字体族的分片,整页返回值仍按全部需求判定(Codex R1 F9)。
 */
export function warmBriefFonts(
  requests,
  fontSet = typeof document !== 'undefined' ? document.fonts : null,
) {
  if (!Array.isArray(requests) || requests.length === 0) return Promise.resolve(true);
  const active = requests.filter((req) => req?.text);
  if (active.length === 0) return Promise.resolve(true);
  if (!fontSet || typeof fontSet.load !== 'function') return Promise.resolve(false);

  const families = registeredFamiliesOf(fontSet);
  const loadable = active.filter((req) => families.has(req.family));
  const hasMissingFamily = loadable.length !== active.length;
  if (loadable.length === 0) return Promise.resolve(false);

  const tasks = loadable.map((req) => {
    try {
      return Promise.resolve(fontSet.load(req.descriptor, req.text));
    } catch {
      return Promise.resolve(null);
    }
  });
  return Promise.allSettled(tasks)
    .then(() => !hasMissingFamily && areBriefFontsReady(active, fontSet));
}

/**
 * 在预算时间内等待早报字体齐备:
 * - 已在内存就绪 → 立即返回 'ready';
 * - 任一必需字体族尚未注册(如样式表 404) → 已注册字体族照常启动后台预热,同时立即返回 'fallback' 不空转预算;
 * - 预算内加载完成(如 HTTP 磁盘缓存命中) → 返回 'ready';
 * - 超出预算 → 返回 'fallback',同时已发出的 load 请求继续在后台静默填满浏览器缓存。
 */
export function settleBriefFonts(
  requests,
  {
    fontSet = typeof document !== 'undefined' ? document.fonts : null,
    budgetMs = BRIEF_FONT_BUDGET_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
    signal = null,
  } = {},
) {
  if (areBriefFontsReady(requests, fontSet)) return Promise.resolve('ready');
  const allRegistered = areBriefFontFamiliesRegistered(requests, fontSet);
  const warming = warmBriefFonts(requests, fontSet);
  if (!allRegistered || !(budgetMs > 0) || signal?.aborted) return Promise.resolve('fallback');

  return new Promise((resolve) => {
    let done = false;
    let onAbort = null;
    const finish = (result, timerId) => {
      if (done) return;
      done = true;
      if (timerId !== undefined) clearTimer(timerId);
      if (signal && onAbort) signal.removeEventListener('abort', onAbort);
      resolve(result);
    };
    const timer = setTimer(() => finish('fallback', undefined), budgetMs);
    if (signal) {
      onAbort = () => finish('fallback', timer);
      signal.addEventListener('abort', onAbort, { once: true });
    }
    warming.then((ok) => finish(ok ? 'ready' : 'fallback', timer));
  });
}
