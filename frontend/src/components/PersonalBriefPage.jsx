import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { ArrowDown, ArrowRight, ArrowUpRight, CalendarDays, ChevronDown, ChevronRight, Loader2, Star, Undo2, Zap } from 'lucide-react';
import {
  completeInterestOnboarding,
  ensurePersonalBrief,
  fetchPersonalBrief,
  fetchPersonalBriefs,
  fetchTodayPersonalBrief,
} from '../api';
import { flushPendingInterestSaves } from '../utils/interestSaveQueue';
import { rebuildToast } from '../utils/briefRebuild';
import { briefFace, briefPollDelay, briefPollKind, isBriefPreparing, isBriefRefreshing, isBriefSwap } from '../utils/briefRefresh';
import { createRequestOrder, createSoftSwap, followToday, isReplacedView, scopeKeyOf } from '../utils/briefSwap';
import { guestEdition } from '../utils/guestCopy';
import LogoMark from './LogoMark';
import BriefPodcastGuide from './BriefPodcastGuide';
import BriefHistoryCalendar, { BriefHistorySheet } from './BriefHistoryCalendar';
import { HeadTitle, MobileHeader } from './mobile/MobileHeader';
import { useLongPress } from '../hooks/useLongPress';
import { compactLayoutMatches } from '../hooks/useCompactLayout';
import { briefSelectionCounts, VALUE_LANES } from '../utils/briefStats';
import { briefMenuArticle } from '../utils/briefMenu';
import { resolveCompany } from '../sourceTaxonomy';
import { formatDateTime, formatRelativeTime } from '../utils/datetime';
import { fmtDayKey, WEEKDAY_CHARS } from '../utils/readerTime';
import { latinLang } from '../utils/readerText';
import { titleView } from '../utils/titleDisplay';
import {
  areBriefFontsReady,
  BRIEF_FONT_BUDGET_MS,
  collectBriefFontRequests,
  collectStaticBriefFontRequests,
  degradedHeadlineTitleOf,
  editionFontKeyOf,
  emptyEditionTitleOf,
  groupBriefEdition,
  projectReadyBriefEdition,
  resolveBriefPosterState,
  sameBriefEdition,
  settleBriefFonts,
  warmBriefFonts,
} from '../utils/briefFontGate';
import { TitleFontModeContext } from '../hooks/useTitleFit';
import { useTitlePreference } from '../hooks/useTitlePreference';
import { scrollBehavior } from '../motion';
import DisplayTitle from './DisplayTitle';
import { interestSelectionLabel, normalizeInterestMatches } from '../utils/interestMatches';
import { qualityScoreText, scoreTierClass, scoreDisclaimer, SCORE_DIMENSION_LABELS } from '../utils/analysis';
import { scoreDimensionOf, scoreOf } from '../utils/briefScore';
import { enterBrief, leaveBrief, swapInBrief } from '../utils/spatialMotion';
import { historyMatchesToday } from '../utils/readerTrimHelpers';

// ── 我的早报 ──
// issue #184「夜航」版式(样页 docs/design/visual-refine-final/brief.html;用户拍板:保留左轨、取消日期中栏、
// 往期从右上角「往期」日历与页尾「本期编排」切换;目检返修把字号、英文原标题斜体衬线对回原「夜航」样页):
//   ① 海报 = 眉头(早报 · 日期)+ 头条(宋体大标题 / 原标题 / 来源与时间 / 摘要 / 阅读全文 · 收藏)+ 右侧评分栏
//      (维度名 · 宋体渐变大数字 · 评分依据 · 入选理由),背后一层 AI 渐变环境光;
//   ② 板块 = 左侧 sticky 板块名 + 右侧条目(宋体标题 / 两行摘要 / 来源 · 时间 · 分数 · 兴趣),板块顺序沿用后端
//      SECTION_ORDER、板块内分数降序;
//   ③ 本期编排 = 编排时刻与版次 / 入选事实句 + 调整兴趣 / 头条规则 / 往期日期。
// 头条:有「重大事件」取第一条,否则取新闻通道里新闻价值最高的一条;降级版面(订阅源最新更新)不设头条——
// 没达到入选标准的内容不该被印成头版,海报位改为一句如实说明。编排中 / 失败 / 没有早报等状态替换海报的头条位,
// 眉头与「往期」照常可用。
// 没有重编入口(issue #343):今天的早报由系统自动换版——新内容落地、读者改了兴趣或订阅、生成失败后重试——页面按后端给的
// refresh_pending 隔一会儿再取一次;取到新的一版时,读者停在页首或刚切回页面就直接换,正往下读就先不换(回到页首再换),
// 不出提示。被换下的版本不进往期;带着旧版本号从正文返回时照旧落回原位,回到页首时换成当前这一版。
// 沿用的行为(issue #23 / #33 / #56 / #74 / #178 历次):外出返回(点条目进原文时交出 {日期, 版次, 卷动位置,
// 条目序列},阅读窗出返回带,回来时落回原位并短暂高亮刚读过的那条)、社交条目点开即原链、订阅外条目「+ 订阅」、
// 首登兴趣引导横幅、空态 / 失败态的「先去看文章」出口、深度阅读 / 播客精选两个按内容价值入选的板块。
// 桌面占「源栏 + 条目列 + 阅读窗」整幅(grid-column 2 / -1);移动壳同一张页面,单列。
// 游客(issue #213):看的是按默认订阅编排的共享游客版——眉头下恒为「游客版」说明行 + 登录入口,选篇理由改说「默认订阅的」;
// 自动换版对游客版同样生效。
// 手机档(issue #230 批 3b,样页 docs/design/issue-230-mobile/ 早报屏):头条整块可点(按下压暗、缩 0.99,摘要下文字级「全文 ›」,
// 没有实底「阅读全文」与收藏钮)、板块条目是夜航卡(不带英文原标题与收藏星,头条保留原标题)、收藏等动作走长按动作单
// (onItemMenu,MobileReader 复用文章动作单;动作单上方是抬起的预览卡)、板块名吸在页头之下、往期是底页月历(BriefHistorySheet)。

const TERMINAL = new Set(['ready', 'degraded', 'failed', 'superseded']);
const LIVE = new Set(['pending', 'generating']);
const HISTORY_LIMIT = 100;
// 「停在页首」的容差:卷动不超过它,取到新的一版就直接换(issue #343)
const TOP_SLOP = 24;
const PAST_CHIPS = 7;

const weekdayOf = (key) => {
  const d = new Date(`${key}T00:00:00`);
  return Number.isNaN(d.getTime()) ? '' : `周${WEEKDAY_CHARS[d.getDay()]}`;
};
const dateTextOf = (key) => `${Number(key.slice(5, 7))}月${Number(key.slice(8, 10))}日`;
const clockOf = (iso) => (iso ? formatDateTime(iso).slice(11, 16) : '');

// 日期的人话名:今天 / 昨天 / 9月3日
function dayNameOf(key, todayKey) {
  if (key === todayKey) return '今天';
  const y = new Date(`${todayKey}T00:00:00`);
  y.setDate(y.getDate() - 1);
  if (key === fmtDayKey(y)) return '昨天';
  return dateTextOf(key);
}

// 选篇理由(v3.54 §3):四个词回答同一个问题「它为什么在这」。前两个是「为你」的证据(accent),
// 后两个只是诚实交代(faint)。「今日最重要」一类说过头的词不用——一篇 6 分稿叫不出「最重要」。
function whyOf(item, snapshot, matches = []) {
  if (item.selection_lane === 'breaking') {
    const basis = item.breaking?.basis;
    const count = item.breaking?.source_count || 0;
    const detail = basis === 'official' ? '官方一手' : count >= 2 ? `${count} 家来源` : '';
    return { cls: 'is-breaking', icon: true, text: detail ? `重大事件 · ${detail}` : '重大事件', title: item.selection_reason || snapshot.selection_reason || '今日重大事件' };
  }
  if (snapshot.is_latest_update) return { cls: 'is-fallback', text: '最新更新', title: item.selection_reason || snapshot.selection_reason || '' };
  // An incidental match never replaces the actual quality/value/breaking lane.
  if (item.selection_lane === 'interest') return { cls: 'is-interest', text: interestSelectionLabel(item, matches), title: item.selection_reason || snapshot.selection_reason || '' };
  const byValue = VALUE_LANES.has(item.selection_lane);
  return { cls: '', text: byValue ? (interestSelectionLabel(item, matches) || '内容价值入选') : '新闻价值入选', title: item.selection_reason || snapshot.selection_reason || '' };
}

// 一条的展示要素:标题(按偏好选中文译名或原题)、摘要、来源、分数与维度、理由、订阅态——海报头条与板块条目共用
function viewOf(item, source, preferChinese, guest = false) {
  const snapshot = item.snapshot || {};
  const dimension = scoreDimensionOf(item);
  const shownScore = scoreOf(item);
  const interests = guest ? [] : normalizeInterestMatches(item);
  const sourceName = snapshot.source_name || source?.name || snapshot.source_id || '未知来源';
  // 中文标题(v3.52.1,issue #33 §4):编排后补的 title_zh 作主标题,原标题降为其下小字;
  // 「优先显示中文」关闭时只显示快照原题(issue #218,只选不改,版面快照不动)
  const titles = titleView(snapshot, preferChinese);
  return {
    snapshot,
    dimension,
    dimensionLabel: SCORE_DIMENSION_LABELS[dimension],
    score: qualityScoreText(shownScore),
    scoreTier: scoreTierClass(shownScore),   // issue #54
    // 评分依据随维度(issue #178 第二波):内容价值有自己的理由
    reason: (dimension === 'content' ? snapshot.content_value_reason : snapshot.score_reason) || snapshot.score_reason || '',
    interests,
    why: whyOf(item, snapshot, interests),
    // one_sentence_summary 自 v3.45.1 取缔;历史 edition 快照仍带该键,保留回退读取
    summary: snapshot.summary || snapshot.one_sentence_summary || '',
    sourceName,
    company: source ? resolveCompany(source) : resolveCompany({ source_id: snapshot.source_id, name: sourceName, user_source: true }),
    title: titles.title,
    titleOrig: item.hideOrig ? '' : titles.orig,
    // 订阅外(v3.54「订阅 ∪ 兴趣」):快照事实 subscribed=false,且当前仍未订阅(订阅后即不再画,不必等重编)
    unsubscribed: snapshot.subscribed === false && !(source && source.subscribed) && !!snapshot.source_id,
  };
}

function SubscribeChip({ view, onSubscribeSource }) {
  if (!view.unsubscribed) return null;
  return (
    <button
      type="button"
      className="bp-unsub"
      title="订阅这个来源"
      aria-label={`订阅 ${view.sourceName}`}
      onClick={() => onSubscribeSource?.(view.snapshot.source_id)}
    />
  );
}

// 「兴趣 · X」「重大事件 · …」两种是「为你」的证据,上元信息行;「新闻价值入选」之类只在悬停说明里
function WhyMark({ why }) {
  if (why.cls !== 'is-interest' && why.cls !== 'is-breaking') return null;
  return (
    <span className={`bp-why ${why.cls}`} title={why.title}>
      {why.icon && <Zap aria-hidden="true" />}
      {why.text}
    </span>
  );
}

// Only names from this edition's owner-scoped projection appear on the card.
function BriefInterestMark({ view, guest = false }) {
  if (guest) return null;
  const names = [...new Set(view.interests.map((match) => match.name))];
  if (!names.length) return null;
  return <p className="bp-interest-topics text-sm">有你感兴趣的内容</p>;
}

// issue #103「另见 N 篇」:同一事件的其它报道(编排时的不可变快照,只含读者可见来源);
// N 数篇(用户目检拍板:按来源计会把同源两篇算成一,少报),列表逐篇;链接开新窗(是另一来源的稿,不是本条)
function relatedOf(snapshot) {
  const rows = Array.isArray(snapshot?.related_sources) ? snapshot.related_sources : [];
  return rows.filter((row) => row && row.url);
}

function RelatedChip({ links, open, onToggle }) {
  if (!links.length) return null;
  return (
    <button
      type="button"
      className={`bp-also ${open ? 'is-open' : ''}`}
      aria-expanded={open}
      title={open ? '收起同一事件的其它报道' : '同一事件的其它报道'}
      onClick={onToggle}
    >
      另见 {links.length} 篇
    </button>
  );
}

function OriginEventChip({ origin, item, onOpenEvent }) {
  if (!origin?.event_id || !origin?.title || !onOpenEvent) return null;
  const date = String(origin.first_report_at || '').slice(0, 10);
  const tip = date ? `${date} · ${origin.title}` : origin.title;
  return (
    <button
      type="button"
      className="bp-also bp-origin"
      title={tip}
      onClick={() => onOpenEvent({ event_id: Number(origin.event_id), title: String(origin.title) }, item)}
    >
      前序 · {origin.title}
    </button>
  );
}

function RelatedList({ links, open }) {
  if (!open || !links.length) return null;
  return (
    <ul className="bp-also-list">
      {links.map((row) => {
        const title = row.title_zh || row.title || row.url;
        return (
          <li key={row.article_id || row.url}>
            <a className="bp-also-link" href={row.url} target="_blank" rel="noopener noreferrer" lang={latinLang(title)}>
              <span className="bp-also-src">{row.source_name || row.source_id || '来源'}</span>
              <span className="bp-also-title">{title}</span>
            </a>
          </li>
        );
      })}
    </ul>
  );
}

function FavoriteButton({ articleId, favoriteIds, onToggleFavorite, label = false }) {
  if (!articleId || !onToggleFavorite) return null;
  const on = Boolean(favoriteIds?.has(articleId));
  return (
    <button
      type="button"
      className={`${label ? 'bp-btn' : 'bp-fav'} ${on ? 'is-on' : ''}`}
      aria-pressed={on}
      aria-label={on ? '取消收藏' : '收藏'}
      title={on ? '取消收藏' : '收藏'}
      onClick={() => onToggleFavorite(articleId)}
    >
      <Star aria-hidden="true" fill={on ? 'currentColor' : 'none'} />
      {label && (on ? '已收藏' : '收藏')}
    </button>
  );
}

// 板块条目。手机档(issue #230 批 3b,样页拍板 13 / 14):不带英文原标题与收藏星(收藏走长按动作单与正文页),
// 分数挪到元信息行尾;整卡可点(标题按钮 ::after 拉伸)、可长按(press = useLongPress 的绑定),anchored = 动作单正指着它
function BriefItem({ item, source, flash, onOpen, onOpenEvent = null, onSubscribeSource, favoriteIds, onToggleFavorite, guideProps, mobile = false, press = null, anchored = false, interestProps = {}, preferChinese: preferChineseProp = undefined }) {
  const { preferChinese: ctxPreferChinese } = useTitlePreference();
  const preferChinese = preferChineseProp ?? ctxPreferChinese;
  const view = viewOf(item, source, preferChinese, interestProps.guest);
  const { snapshot } = view;
  const related = relatedOf(snapshot);
  const [showRelated, setShowRelated] = useState(false);
  const score = view.score && (
    <span className="bp-score" title={`${view.dimensionLabel} ${view.score}。${scoreDisclaimer(view.dimension)}`} aria-label={`${view.dimensionLabel}分 ${view.score}`}>
      <span className={`ai-grad-text ${view.scoreTier}`}>{view.score}</span>
    </span>
  );
  return (
    <article className={`bp-item ${flash ? 'is-just-read' : ''}${anchored ? ' is-ctx-anchor' : ''}`} {...(press || {})}>
      {/* 标题按钮是唯一的「打开」控件:::after 拉伸覆盖整条,点条目任意处即打开;收藏与「+ 订阅」浮在覆盖层之上 */}
      <h3 className="bp-item-title" lang={latinLang(view.title)}>
        <button type="button" className="bp-item-open" onClick={() => onOpen(item)}>{mobile ? view.title : <DisplayTitle text={view.title} squeeze={false} />}</button>
      </h3>
      {!mobile && view.titleOrig && <p className="bp-item-orig" lang={latinLang(view.titleOrig)}>{view.titleOrig}</p>}
      {view.summary && <p className="bp-item-sum">{view.summary}</p>}
      <div className="bp-item-meta">
        <span className="bp-src">
          <LogoMark company={view.company} size="s17" emoji={source?.icon} />
          <span className="bp-src-name">{view.sourceName}</span>
        </span>
        <SubscribeChip view={view} onSubscribeSource={onSubscribeSource} />
        {snapshot.publish_date && (
          <span className="bp-time" title={formatDateTime(snapshot.publish_date)}>{formatRelativeTime(snapshot.publish_date, '')}</span>
        )}
        {!mobile && score}
        {view.why.cls === 'is-breaking' && <WhyMark why={view.why} />}
        <BriefPodcastGuide item={item} source={source} {...guideProps} />
        <OriginEventChip origin={snapshot.origin_event} item={item} onOpenEvent={onOpenEvent} />
        <RelatedChip links={related} open={showRelated} onToggle={() => setShowRelated((value) => !value)} />
        {mobile ? score : <FavoriteButton articleId={item.article_id} favoriteIds={favoriteIds} onToggleFavorite={onToggleFavorite} />}
      </div>
      <BriefInterestMark view={view} {...interestProps} />
      <RelatedList links={related} open={showRelated} />
    </article>
  );
}

// 手机档头条(issue #230 批 3b,样页第 1 轮返修第 2 条):整块可点——标题按钮的 ::after 铺满头条块,按下整块压暗一档、缩到 0.99;
// 摘要下只有文字级「全文 ›」提示(没有实底「阅读全文」与收藏钮,收藏走长按);英文原标题保留(拍板 14 只撤板块条目的);
// 评分栏在可点块之外。可长按(press),anchored = 动作单正指着它。
function MobileHeadline({ item, kicker, source, flash, onOpen, onOpenEvent = null, onSubscribeSource, guideProps, press = null, anchored = false, interestProps = {}, preferChinese: preferChineseProp = undefined }) {
  const { preferChinese: ctxPreferChinese } = useTitlePreference();
  const preferChinese = preferChineseProp ?? ctxPreferChinese;
  const view = viewOf(item, source, preferChinese, interestProps.guest);
  const { snapshot } = view;
  const related = relatedOf(snapshot);
  const [showRelated, setShowRelated] = useState(false);
  return (
    <div className={`bp-head is-m ${flash ? 'is-just-read' : ''}`}>
      <div className={`bp-mhead${anchored ? ' is-ctx-anchor' : ''}`} {...(press || {})}>
        <p className="bp-kicker">{kicker}</p>
        <h1 className="bp-title" lang={latinLang(view.title)}>
          <button type="button" className="bp-head-open" onClick={() => onOpen(item)}>{view.title}</button>
        </h1>
        {view.titleOrig && <p className="bp-orig" lang={latinLang(view.titleOrig)}>{view.titleOrig}</p>}
        <p className="bp-meta">
          <span className="bp-src">
            <LogoMark company={view.company} size="s17" emoji={source?.icon} />
            <span className="bp-src-name">{view.sourceName}</span>
          </span>
          <SubscribeChip view={view} onSubscribeSource={onSubscribeSource} />
          {snapshot.publish_date && (
            <span className="bp-time" title={formatDateTime(snapshot.publish_date)}>{formatRelativeTime(snapshot.publish_date, '')}</span>
          )}
          <BriefPodcastGuide item={item} source={source} {...guideProps} />
          <OriginEventChip origin={snapshot.origin_event} item={item} onOpenEvent={onOpenEvent} />
          <RelatedChip links={related} open={showRelated} onToggle={() => setShowRelated((value) => !value)} />
        </p>
        {view.summary && <p className="bp-sum">{view.summary}</p>}
        <BriefInterestMark view={view} {...interestProps} />
        <RelatedList links={related} open={showRelated} />
        <span className="bp-more" aria-hidden="true">全文<ChevronRight aria-hidden="true" /></span>
      </div>
      {view.score && (
        <aside className="bp-verdict" aria-label={view.dimensionLabel}>
          <p className="bp-verdict-label">{view.dimensionLabel}</p>
          <p className="bp-verdict-score" title={scoreDisclaimer(view.dimension)}>
            <span className={`ai-grad-text ${view.scoreTier}`}>{view.score}</span>
          </p>
          {view.reason && <p className="bp-verdict-reason">{view.reason}</p>}
        </aside>
      )}
    </div>
  );
}

// 长按动作单上方的预览卡(issue #230 批 3b,样页拍板 5「长按写清对象 = 抬起预览卡」):与板块条目同一张卡面(标题 · 两行摘要 · 来源 · 时间 · 分数),
// 只读、不可点(aria-hidden,读屏由动作单名「「标题」的操作」说清对象)
export function BriefPeek({ item, source = null, fontFallback = false, preferChinese: preferChineseProp = undefined }) {
  const { preferChinese: ctxPreferChinese } = useTitlePreference();
  const preferChinese = preferChineseProp ?? ctxPreferChinese;
  const view = viewOf(item, source, preferChinese);
  const { snapshot } = view;
  return (
    <div className={`bp-peek${fontFallback ? ' is-font-fallback' : ''}`}>
      <p className="bp-peek-title" lang={latinLang(view.title)}>{view.title}</p>
      {view.summary && <p className="bp-peek-sum">{view.summary}</p>}
      <div className="bp-peek-meta">
        <LogoMark company={view.company} size="s17" emoji={source?.icon} />
        <span className="bp-src-name">{view.sourceName}</span>
        {snapshot.publish_date && <span className="bp-time">{formatRelativeTime(snapshot.publish_date, '')}</span>}
        {view.score && <span className="bp-score"><span className={`ai-grad-text ${view.scoreTier}`}>{view.score}</span></span>}
      </div>
    </div>
  );
}

function Headline({ item, kicker, source, flash, restCount, onOpen, onOpenEvent = null, onSubscribeSource, favoriteIds, onToggleFavorite, guideProps, interestProps = {}, preferChinese: preferChineseProp = undefined }) {
  const { preferChinese: ctxPreferChinese } = useTitlePreference();
  const preferChinese = preferChineseProp ?? ctxPreferChinese;
  const view = viewOf(item, source, preferChinese, interestProps.guest);
  const { snapshot } = view;
  const selectionReason = item.selection_reason || snapshot.selection_reason || '';
  const related = relatedOf(snapshot);
  const [showRelated, setShowRelated] = useState(false);
  return (
    <div className={`bp-head ${flash ? 'is-just-read' : ''}`}>
      <p className="bp-kicker">{kicker}</p>
      {/* 标题可点(鼠标的直觉);键盘与读屏走下方「阅读全文」,标题本身不重复成第二个按钮 */}
      <h1 className="bp-title" lang={latinLang(view.title)} onClick={() => onOpen(item)}><DisplayTitle text={view.title} /></h1>
      {view.titleOrig && <p className="bp-orig" lang={latinLang(view.titleOrig)}>{view.titleOrig}</p>}
      <div className={`bp-lower ${view.score ? '' : 'is-solo'}`}>
        <div className="bp-lower-main">
          <p className="bp-meta">
            <span className="bp-src">
              <LogoMark company={view.company} size="s17" emoji={source?.icon} />
              <span className="bp-src-name">{view.sourceName}</span>
            </span>
            <SubscribeChip view={view} onSubscribeSource={onSubscribeSource} />
            {snapshot.publish_date && (
              <span className="bp-time" title={formatDateTime(snapshot.publish_date)}>{formatRelativeTime(snapshot.publish_date, '')}</span>
            )}
            <BriefPodcastGuide item={item} source={source} {...guideProps} />
            <OriginEventChip origin={snapshot.origin_event} item={item} onOpenEvent={onOpenEvent} />
            <RelatedChip links={related} open={showRelated} onToggle={() => setShowRelated((value) => !value)} />
          </p>
          {view.summary && <p className="bp-sum">{view.summary}</p>}
          <BriefInterestMark view={view} {...interestProps} />
          <RelatedList links={related} open={showRelated} />
          <div className="bp-actions">
            <button type="button" className="bp-btn is-primary" onClick={() => onOpen(item)}>
              阅读全文
              <ArrowRight aria-hidden="true" />
            </button>
            <FavoriteButton articleId={item.article_id} favoriteIds={favoriteIds} onToggleFavorite={onToggleFavorite} label />
          </div>
        </div>
        {view.score && (
          <aside className="bp-verdict" aria-label={view.dimensionLabel}>
            <p className="bp-verdict-label">{view.dimensionLabel}</p>
            <p className="bp-verdict-score" title={scoreDisclaimer(view.dimension)}>
              <span className={`ai-grad-text ${view.scoreTier}`}>{view.score}</span>
            </p>
            {view.reason && <p className="bp-verdict-reason">{view.reason}</p>}
            {!view.interests.length && (selectionReason || view.why.text) && (
              <p className="bp-verdict-why">{selectionReason || view.why.text}</p>
            )}
          </aside>
        )}
      </div>
      {restCount > 0 && (
        <span className="bp-cue">
          <ArrowDown aria-hidden="true" />
          还有 {restCount} 条
        </span>
      )}
    </div>
  );
}

function PosterSkeleton() {
  return (
    <div className="bp-skel skeleton-delay" aria-hidden="true">
      <div className="skeleton bp-skel-kicker" />
      <div className="skeleton bp-skel-title" />
      <div className="skeleton bp-skel-title is-short" />
      <div className="skeleton bp-skel-line" />
      <div className="skeleton bp-skel-line" />
      <div className="skeleton bp-skel-line is-short" />
    </div>
  );
}

export default function PersonalBriefPage({
  showToast,
  onManageSubscriptions,
  onManageInterests = null, // 「调整兴趣」深链发现页兴趣段(v3.54 §3)
  onSubscribeSource = null, // 订阅外条目「+ 订阅」就地订阅(source_id)
  onOpenArticle,
  supersedePendingOpen = null, // 直接开外链前作废在途的站内打开(慢网下先点内链条目再点社交条目)
  sourceMap = {},
  interestVersion = 0,
  subscribedIds = null, // 读者的订阅集合:内容变了说明今天这一版会被换,页面悄悄再取一次(issue #343)
  mobile = false,
  // 收藏(issue #184 海报与条目的星):阅读器的收藏集合与切换,与条目列 / 阅读窗同一份状态
  favoriteIds = null,
  onToggleFavorite = null,
  // ── issue #56 首屏:首登引导横幅(onboarding)+ 设置兴趣/跳过回调 + 「去看文章」出口 ──
  onboarding = false,
  onSetupInterests = null,      // 「设置兴趣」→ 发现页兴趣段
  onOnboardingCompleted = null, // 「稍后再说」写完 complete_onboarding 后通知父级更新账号快照
  onBrowse = null,              // 「去看文章」→ 关早报页落文章容器
  // 从阅读窗「返回我的早报」回来时带的外出上下文 {date, revision, scrollTop, itemId};挂载时一次性读取
  restore = null,
  // 跨版式交接(审计 M-36,issue #230 批 4a):ReaderWorkspace 的 {keep, take}。换版式(跨 1024)卸载前交出正在看的那一期
  // 与读到的比例 {date, revision, progress},另一种版式的早报页挂载时取走接着看;切 Tab / 关早报这类卸载不交接(仍是「新开」)
  placeKeeper = null,
  guest = false,
  onGuestLogin = null,
  // 手机壳页头的领位(issue #230 第 2 批,拍板 31 B):头像钮由 MobileReader 传入;只有手机传,桌面眉头不动
  mobileLead = null,
  // 手机档长按动作单(issue #230 批 3b,拍板 13 / 5):onItemMenu(文章形状, {anchorKey, preview}) 由 MobileReader 打开动作单;
  // menuAnchorKey = 动作单正指着的条目(`brief:<条目 id>`),那张卡淡到 35%
  onItemMenu = null,
  menuAnchorKey = null,
  onOpenEvent = null,
}) {
  const interestProps = { guest };
  const guideProps = { guest, showToast };
  const { preferChinese } = useTitlePreference();
  const preferChineseRef = useRef(preferChinese);
  const mobileRef = useRef(mobile);
  const guestRef = useRef(guest);
  // 单调递增的用户选择代次(Codex R4 F2):语言偏好、版式、游客态或主动选日期/版次任一变化即 +1,
  // 彻底阻断「等待期间切走偏好、淡出 150ms 内又切回原偏好」的 ABA 复用失效超时预算。
  const choiceEpochRef = useRef(0);
  const [choiceEpoch, setChoiceEpoch] = useState(0);
  const [lastPrefs, setLastPrefs] = useState(() => ({ preferChinese, mobile, guest }));
  useLayoutEffect(() => {
    preferChineseRef.current = preferChinese;
    mobileRef.current = mobile;
    guestRef.current = guest;
    choiceEpochRef.current = choiceEpoch;
  }, [preferChinese, mobile, guest, choiceEpoch]);
  const restoreRef = useRef(restore);
  const [flashId, setFlashId] = useState(null);
  const [history, setHistory] = useState([]);
  const [today, setToday] = useState(null); // {status, edition}
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [sel, setSel] = useState(() => (
    restore ? { date: restore.date, revision: restore.revision ?? null } : { date: null, revision: null }
  )); // date=null → 今天
  const selRef = useRef(sel);
  useEffect(() => { selRef.current = sel; });
  const [detail, setDetail] = useState({ key: '', edition: null, loading: false, error: '', timedOutFont: null });
  const [histOpen, setHistOpen] = useState(false);
  // 手机往期底页每次打开都是新实例(月份、版次回到正在看的那天),关的时候不立刻卸载、留给 Sheet 播退场(审计 M-33,批 4a)
  const [histSession, setHistSession] = useState(0);
  useLayoutEffect(() => { if (histOpen) setHistSession((n) => n + 1); }, [histOpen]);
  const histTriggerRef = useRef(null);
  const cacheRef = useRef(new Map()); // 终态 edition 不可变,按 date#revision 缓存
  const sheetRef = useRef(null);
  // 吸顶目录(issue #279 第四批,桌面):读到哪一个板块,目录上那一项点亮;点目录跳到那个板块
  const [activeAct, setActiveAct] = useState('');
  const tocPinRef = useRef(0);   // 点了目录之后的一小段时间(平滑滚动中)不让滚动事件改写点亮项;存的是解除它的计时器
  const syncToc = useCallback(() => {
    const sheet = sheetRef.current;
    if (!sheet || tocPinRef.current) return;
    const line = sheet.getBoundingClientRect().top + 44 + 56;   // 目录条的高度,加一点余量
    const acts = [...sheet.querySelectorAll('.bp-act')];
    let current = '';
    acts.forEach((el) => { if (el.getBoundingClientRect().top <= line) current = el.dataset.act || ''; });
    // 还没有哪个板块滚到目录条下面、但第一个板块已经进了视口:读的就是它
    if (!current && acts[0] && acts[0].getBoundingClientRect().top < sheet.getBoundingClientRect().bottom - 120) current = acts[0].dataset.act || '';
    // 滚到底了:最后一个板块短的话,它的顶够不到目录条下面——读的就是它
    if (acts.length && sheet.scrollTop + sheet.clientHeight >= sheet.scrollHeight - 2) current = acts[acts.length - 1].dataset.act || current;
    setActiveAct(current);
  }, []);
  const jumpToAct = useCallback((key) => {
    const target = [...(sheetRef.current?.querySelectorAll('.bp-act') || [])].find((el) => el.dataset.act === key);
    if (!target) return;
    // 被点的那一项立刻点亮;末尾的短板块滚不到阈值,不能等滚动事件来判
    setActiveAct(key);
    window.clearTimeout(tocPinRef.current);
    tocPinRef.current = window.setTimeout(() => { tocPinRef.current = 0; }, 900);
    target.scrollIntoView({ behavior: scrollBehavior(), block: 'start' });
  }, []);

  const historyItemsRef = useRef(null);
  const historyInFlightRef = useRef(null);
  const historyNeedsRecheckRef = useRef(false);
  const historyFailedRef = useRef(false);
  const todayRef = useRef(null);

  const loadHistory = useCallback(() => {
    const runFetch = (allowQueuedRetryOnFailure = true) => {
      if (historyInFlightRef.current) {
        historyNeedsRecheckRef.current = true;
        return historyInFlightRef.current;
      }
      historyNeedsRecheckRef.current = false;
      let succeeded = false;
      const req = fetchPersonalBriefs(HISTORY_LIMIT)
        .then((data) => {
          const items = data.items || [];
          succeeded = true;
          historyFailedRef.current = false;
          historyItemsRef.current = items;
          setHistory(items);
          return items;
        })
        .catch(() => {
          /* 历史是辅助信息,失败不覆盖今日主状态;记下失败以便打开「往期」时补拉(Codex P2-3) */
          historyFailedRef.current = true;
        })
        .finally(() => {
          historyInFlightRef.current = null;
          const queued = historyNeedsRecheckRef.current;
          historyNeedsRecheckRef.current = false;
          if (!queued) return;
          const cur = todayRef.current;
          if (!TERMINAL.has(cur?.status) || historyMatchesToday(historyItemsRef.current, cur)) return;
          if (succeeded) {
            runFetch(true);
          } else if (allowQueuedRetryOnFailure) {
            // 首次挂载 GET 遇瞬时错误而今日响应期间排过复核:仅消费一次重试预算,绝不无限自循环(Codex P2-3)。
            runFetch(false);
          }
        });
      historyInFlightRef.current = req;
      return req;
    };
    return runFetch(true);
  }, []);

  // 打开「往期」月历时若历史曾拉取失败或尚未就绪,按需补拉一次(Codex P2-3)。
  useEffect(() => {
    if (histOpen && (historyFailedRef.current || historyItemsRef.current === null)) {
      loadHistory();
    }
  }, [histOpen, loadHistory]);

  // 今天的早报由系统自动换版(issue #343:新内容落地 / 读者改了兴趣或订阅 / 失败后重试),读者不操作。
  // 取到新的一版时:读者正往下读今天这版 → 先留着(heldTodayRef),回到页首或切回页面再换;其余情况直接放上版面。
  const heldTodayRef = useRef(null);
  const readingRef = useRef(false);
  const usesTodayRef = useRef(true);   // 眼前看的是不是今天这一版(看往期时版面不归这里换)
  // 系统换上来的版面不硬切(不是读者点出来的,硬切像页面自己跳了一下):旧版面先淡出,淡完才把新的放上去,
  // 放上去的那次提交(swapTick)里新版面淡入并上移。排程在 utils/briefSwap 的 createSoftSwap(淡出期间再来的同一类以最后一份为准)
  const [swapTick, setSwapTick] = useState(0);
  const [swap] = useState(() => createSoftSwap({ onLand: () => setSwapTick((n) => n + 1) }));
  const softSwap = useCallback((kind, apply) => swap.run(kind, apply, () => leaveBrief(sheetRef.current)), [swap]);
  useEffect(() => () => { swap.dispose().forEach((animation) => animation.cancel()); }, [swap]);
  const putToday = useCallback((data) => {
    const prev = todayRef.current;
    const todayEd = data?.edition;
    const candidate = data?.timedOutFont || null;
    const targetDate = todayEd?.report_date || fmtDayKey(new Date());
    const latestSel = selRef.current;
    const stillShowsToday = (!latestSel?.date || latestSel.date === targetDate)
      && (latestSel?.revision == null || latestSel.revision === todayEd?.revision);
    let validTimedOut = null;
    if (candidate && candidate.epoch === choiceEpochRef.current && stillShowsToday && todayEd) {
      const currentGuest = guestRef.current;
      const currentEd = currentGuest ? guestEdition(todayEd) : todayEd;
      const currentKey = `ed:${editionFontKeyOf(currentEd, {
        preferChinese: preferChineseRef.current,
        mobile: mobileRef.current,
        guest: currentGuest,
      })}`;
      if (currentKey === candidate.key) validTimedOut = candidate;
    }
    const nextToday = data ? { ...data, timedOutFont: validTimedOut } : data;
    todayRef.current = nextToday;
    setToday(nextToday);
    // 带着版本号看今天(从正文返回留的位置)时,今天这一版换了,选择跟着换——否则眼前仍是被换下的那一版
    setSel((sel) => followToday(sel, prev, data));
    if (TERMINAL.has(data?.status) && !historyMatchesToday(historyItemsRef.current, data)) loadHistory();
  }, [loadHistory]);
  // soft:后台换上来的(轮询、切回页面、放下留着的那一版)——版面真的变了才演;首次载入与读者自己触发的直接放。
  // 旧版面正在淡出时不管哪一种都排进去,免得淡完又被先前那一份盖回来
  const showToday = useCallback((data, { soft = false } = {}) => {
    heldTodayRef.current = null;
    const changed = soft && usesTodayRef.current && briefFace(todayRef.current) !== briefFace(data);
    if (swap.leaving() || changed) softSwap('today', () => putToday(data));
    else putToday(data);
  }, [putToday, softSwap, swap]);
  const releaseHeldToday = useCallback(() => {
    if (heldTodayRef.current) showToday(heldTodayRef.current, { soft: true });
  }, [showToday]);

  // quiet:后台再取(轮询 / 切回页面 / 订阅范围变了)——失败不盖掉眼前的版面;force:不管读到哪都换(首次载入、读者自己触发的)。
  // 几路请求可以重叠:更晚发出的已经被采用之后,迟到的旧响应(成功或失败)不再采用
  const [order] = useState(createRequestOrder);
  const loadToday = useCallback(async ({ ensure = false, quiet = false, force = false } = {}) => {
    const seq = order.begin();
    if (!quiet) setError('');
    try {
      let data = ensure ? await ensurePersonalBrief() : await fetchTodayPersonalBrief();
      if (!order.current(seq)) return data;
      const todayEd = data?.edition;
      const todayTerm = Boolean(todayEd && TERMINAL.has(data?.status || todayEd.status));
      let timedOutFont = null;
      const targetDate = todayEd?.report_date || fmtDayKey(new Date());
      if (todayTerm) {
        const startedEpoch = choiceEpochRef.current;
        const isGuest = guestRef.current;
        const projectedEd = isGuest ? guestEdition(todayEd) : todayEd;
        const opts = {
          preferChinese: preferChineseRef.current,
          mobile: mobileRef.current,
          isToday: true,
          guest: isGuest,
        };
        const reqs = collectBriefFontRequests(projectedEd, opts);
        const activeSel = selRef.current;
        const selShowsToday = (!activeSel?.date || activeSel.date === targetDate)
          && (activeSel?.revision == null || activeSel.revision === todayEd.revision);
        const willHold = !force && readingRef.current && isBriefSwap(todayRef.current, data);
        const sameAsCurrent = sameBriefEdition(todayRef.current?.edition, todayEd);
        if (!selShowsToday || willHold || sameAsCurrent) {
          // 后台请求(正在看往期 / 滚在半腰暂存新版 / 同版补译轮询):只静默预热缓存,绝不暂存 fallback 决策(Codex R1 F1/F2)
          warmBriefFonts(reqs);
        } else {
          const mode = await settleBriefFonts(reqs, { budgetMs: BRIEF_FONT_BUDGET_MS });
          if (mode === 'fallback' && choiceEpochRef.current === startedEpoch) {
            timedOutFont = { key: `ed:${editionFontKeyOf(projectedEd, opts)}`, epoch: startedEpoch };
          }
        }
      }
      if (!order.adopt(seq)) return data;
      setError('');   // 取到了:先前那次载入失败留下的错误不该再盖着版面(后台再取成功也算)
      if (!force && readingRef.current && isBriefSwap(todayRef.current, data)) {
        heldTodayRef.current = data;
      } else {
        if (timedOutFont && data) data = { ...data, timedOutFont };
        showToday(data, { soft: quiet });
      }
      return data;
    } catch (err) {
      if (!quiet && order.current(seq)) setError(err.message || '加载今日早报失败，请重试');
      return null;
    }
  }, [order, showToday]);

  // 挂载时取走另一种版式交过来的位置。它比外出上下文(restore)新:交接器只在真跨 1024 卸载时存、下一次挂载即取走,
  // 而父级的 restore 是从正文返回那次留下的、之后没清——正文返回 → 换日期 / 版次 → 跨版式时,以交接的这份为准
  // (codex 检视第 1 轮 P2,审计 M-36 漏掉的路径)。StrictMode 的二次挂载取到空,不覆盖
  useEffect(() => {
    const place = placeKeeper?.take?.();
    if (place) restoreRef.current = place;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    setLoading(true);
    const r = restoreRef.current;
    const nextSel = r ? { date: r.date, revision: r.revision ?? null } : { date: null, revision: null };
    selRef.current = nextSel;
    setSel(nextSel);
    setHistOpen(false);
    loadToday({ ensure: true, force: true }).finally(() => setLoading(false));
    loadHistory();
  }, [interestVersion, loadToday, loadHistory]);

  const todayStatus = today?.status;
  // 后端说今天这版还会被换(refresh_pending)或正在编:隔一会儿再取一次。间隔按这一档已经等了多久算(briefPollDelay)
  const pollKind = briefPollKind(today);
  useEffect(() => {
    if (!pollKind) return undefined;
    const started = Date.now();
    let timer = 0;
    const again = () => {
      timer = window.setTimeout(() => { loadToday({ quiet: true }); again(); }, briefPollDelay(pollKind, Date.now() - started));
    };
    again();
    return () => window.clearTimeout(timer);
  }, [pollKind, loadToday]);
  // 读者的订阅范围变了(条目上的「+ 订阅」、手机长按菜单里订阅 / 退订……):今天这一版会被换,而此前可能已经不轮询了——
  // 悄悄再取一次,后端回 soon 之后轮询与页头的「正在编排」自己接上。不走带骨架屏的整页重载,不打断阅读
  const scopeKey = useMemo(() => scopeKeyOf(subscribedIds), [subscribedIds]);
  const scopeKeyRef = useRef(scopeKey);
  useEffect(() => {
    if (scopeKeyRef.current === scopeKey) return;
    scopeKeyRef.current = scopeKey;
    loadToday({ quiet: true });
  }, [scopeKey, loadToday]);
  // 切回这个页面:留着没换的那一版现在换上,顺带再取一次(后台标签页的定时器会被浏览器压慢)
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState !== 'visible') return;
      releaseHeldToday();
      loadToday({ quiet: true, force: true });
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [loadToday, releaseHeldToday]);

  const todayEdition = today?.edition || null;
  const todayKey = todayEdition?.report_date || fmtDayKey(new Date());

  // 历史 → 按天分组(版次降序);今天恒在首位,并用 today 载荷里更新的那一版覆盖/补入
  const days = useMemo(() => {
    const byDate = new Map();
    const push = (edition) => {
      if (!edition?.report_date) return;
      const list = byDate.get(edition.report_date) || [];
      const idx = list.findIndex((row) => row.revision === edition.revision);
      if (idx >= 0) list[idx] = { ...list[idx], ...edition, items: undefined };
      else list.push({ ...edition, items: undefined });
      byDate.set(edition.report_date, list);
    };
    history.forEach(push);
    if (todayEdition) push(todayEdition);
    if (!byDate.has(todayKey)) byDate.set(todayKey, []);
    return [...byDate.entries()]
      .sort(([a], [b]) => (a < b ? 1 : -1))
      .map(([key, revisions]) => {
        revisions.sort((a, b) => b.revision - a.revision);
        return { key, revisions, latest: revisions[0] || null };
      });
  }, [history, todayEdition, todayKey]);

  const selDate = sel.date || todayKey;
  const isToday = selDate === todayKey;
  const selDay = days.find((day) => day.key === selDate) || { key: selDate, revisions: [], latest: null };
  const selRevision = sel.revision ?? selDay.latest?.revision ?? null;
  const usesToday = isToday && (sel.revision == null || sel.revision === todayEdition?.revision);
  const viewKey = `${selDate}#${selRevision ?? 'latest'}`;

  useEffect(() => {
    if (usesToday) return undefined;
    const cached = cacheRef.current.get(viewKey);
    if (cached) {
      setDetail({ key: viewKey, edition: cached, loading: false, error: '', timedOutFont: null });
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    const startedEpoch = choiceEpochRef.current;
    setDetail({ key: viewKey, edition: null, loading: true, error: '', timedOutFont: null });
    fetchPersonalBrief(selDate, selRevision)
      .then(async (fetchedEdition) => {
        if (cancelled) return;
        let timedOutFont = null;
        if (TERMINAL.has(fetchedEdition?.status)) {
          cacheRef.current.set(viewKey, fetchedEdition);
          const isGuest = guestRef.current;
          const projectedEd = isGuest ? guestEdition(fetchedEdition) : fetchedEdition;
          const opts = {
            preferChinese: preferChineseRef.current,
            mobile: mobileRef.current,
            isToday: false,
            guest: isGuest,
          };
          const reqs = collectBriefFontRequests(projectedEd, opts);
          const mode = await settleBriefFonts(reqs, { budgetMs: BRIEF_FONT_BUDGET_MS, signal: controller.signal });
          if (cancelled) return;
          if (mode === 'fallback' && choiceEpochRef.current === startedEpoch) {
            const currentGuest = guestRef.current;
            const currentEd = currentGuest ? guestEdition(fetchedEdition) : fetchedEdition;
            const expectedKey = `ed:${editionFontKeyOf(projectedEd, opts)}`;
            const currentKey = `ed:${editionFontKeyOf(currentEd, {
              preferChinese: preferChineseRef.current,
              mobile: mobileRef.current,
              guest: currentGuest,
            })}`;
            if (currentKey === expectedKey) timedOutFont = { key: expectedKey, epoch: startedEpoch };
          }
        }
        setDetail({ key: viewKey, edition: fetchedEdition, loading: false, error: '', timedOutFont });
      })
      .catch((err) => {
        if (!cancelled) setDetail({ key: viewKey, edition: null, loading: false, error: err.message || '加载早报失败，请重试', timedOutFont: null });
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [usesToday, viewKey, selDate, selRevision]);

  // 换期回顶
  useEffect(() => {
    if (sheetRef.current) sheetRef.current.scrollTop = 0;
  }, [viewKey]);

  // 「正往下读今天这版」:只有这时取到的新版才先留着。看往期、停在页首都不算
  useEffect(() => {
    usesTodayRef.current = usesToday;
    readingRef.current = usesToday && (sheetRef.current?.scrollTop || 0) > TOP_SLOP;
    if (!readingRef.current) releaseHeldToday();
  }, [usesToday, viewKey, releaseHeldToday]);

  const rawShownEdition = usesToday ? todayEdition : (detail.key === viewKey ? detail.edition : null);
  const rawEdition = useMemo(() => (guest ? guestEdition(rawShownEdition) : rawShownEdition), [guest, rawShownEdition]);
  const detailLoading = !usesToday && (detail.key !== viewKey || detail.loading);
  const status = usesToday ? (todayStatus || rawEdition?.status) : rawEdition?.status;
  // 失败了但系统还会自己重试时也照「编排中」画(issue #343:失败后的重试是自动的,读者面没有重试钮)
  const live = isToday && (LIVE.has(status) || (usesToday && isBriefPreparing(today)));
  const pastDays = useMemo(() => days.filter((day) => day.key !== selDate).slice(0, PAST_CHIPS), [days, selDate]);
  const hasPastDays = pastDays.length > 0;

  // ── 统一字体防跳门控(issue #367,Codex R1/R2 F1/F2/F3/F5) ──
  // 1. 先按 resolveBriefPosterState 单一优先级定出当前应当显示骨架屏、静态说明还是正式版面(防止在途往期骨架遮挡今日错误态);
  // 2. 所有首次上屏的新键统一走同一套门禁:内存已就绪 0ms 直出;否则走 BRIEF_FONT_BUDGET_MS(300ms)异步等待,离开版期进入新骨架即清空旧锁;
  // 3. 同版切换语言偏好等待期间以最新条目列表(rawEdition)为底、保留上一帧语言偏好与已就绪标题,既不闪骨架屏也不短暂复活已移除条目。
  const posterState = useMemo(() => resolveBriefPosterState({
    loading,
    detailLoading,
    error,
    isToday,
    todayStatus,
    live,
    usesToday,
    detailError: detail.error,
    status,
    hasEdition: !!rawEdition,
  }), [loading, detailLoading, error, isToday, todayStatus, live, usesToday, detail.error, status, rawEdition]);

  const isRawSkeleton = posterState.kind === 'skeleton';
  const rawShowEdition = posterState.kind === 'edition';
  const staticTitle = posterState.staticTitle;

  const targetLockKey = isRawSkeleton
    ? ''
    : rawShowEdition
      ? `ed:${editionFontKeyOf(rawEdition, { preferChinese, mobile, guest })}`
      : `st:${viewKey}:${live ? '1' : '0'}:${todayStatus || ''}:${status || ''}:${staticTitle}:${mobile ? 'm' : 'd'}:${hasPastDays ? 'c' : 'n'}`;

  const targetReqs = useMemo(() => {
    if (isRawSkeleton) return collectStaticBriefFontRequests('', { mobile, showCredits: false });
    if (rawShowEdition) return collectBriefFontRequests(rawEdition, { preferChinese, mobile, isToday, guest });
    return collectStaticBriefFontRequests(staticTitle, { mobile, showCredits: hasPastDays });
  }, [isRawSkeleton, rawShowEdition, rawEdition, preferChinese, mobile, isToday, guest, staticTitle, hasPastDays]);

  const [fontWarmTick, setFontWarmTick] = useState(0);
  void fontWarmTick;
  const [gate, setGate] = useState(() => ({
    key: '',
    fallback: false,
    preferChinese,
    edition: null,
    showEdition: false,
    viewKey: '',
  }));

  const bumpChoiceEpoch = () => {
    const nextEpoch = choiceEpochRef.current + 1;
    choiceEpochRef.current = nextEpoch;
    setChoiceEpoch(nextEpoch);
    if (todayRef.current?.timedOutFont) {
      todayRef.current = { ...todayRef.current, timedOutFont: null };
    }
    setToday((prev) => (prev?.timedOutFont ? { ...prev, timedOutFont: null } : prev));
    setDetail((prev) => (prev.timedOutFont ? { ...prev, timedOutFont: null } : prev));
  };

  if (
    lastPrefs.preferChinese !== preferChinese
    || lastPrefs.mobile !== mobile
    || lastPrefs.guest !== guest
  ) {
    setLastPrefs({ preferChinese, mobile, guest });
    setChoiceEpoch(choiceEpoch + 1);
    if (today?.timedOutFont) setToday((prev) => (prev?.timedOutFont ? { ...prev, timedOutFont: null } : prev));
    if (detail.timedOutFont) setDetail((prev) => (prev.timedOutFont ? { ...prev, timedOutFont: null } : prev));
  }

  const activeTimedOut = usesToday
    ? (today?.timedOutFont || null)
    : (detail.key === viewKey ? (detail.timedOutFont || null) : null);

  if (isRawSkeleton) {
    if (gate.key !== '') {
      setGate({
        key: '',
        fallback: false,
        preferChinese,
        edition: null,
        showEdition: false,
        viewKey: '',
      });
    }
  } else if (targetLockKey && gate.key !== targetLockKey) {
    const readyNow = areBriefFontsReady(targetReqs);
    const preTimedOut = !readyNow
      && Boolean(activeTimedOut)
      && activeTimedOut.key === targetLockKey
      && activeTimedOut.epoch === choiceEpoch;
    if (activeTimedOut) {
      if (usesToday) setToday((prev) => (prev?.timedOutFont ? { ...prev, timedOutFont: null } : prev));
      else setDetail((prev) => (prev.timedOutFont ? { ...prev, timedOutFont: null } : prev));
    }
    if (readyNow || preTimedOut) {
      setGate({
        key: targetLockKey,
        fallback: !readyNow,
        preferChinese,
        edition: rawShowEdition ? rawEdition : null,
        showEdition: rawShowEdition,
        viewKey,
      });
    }
  }

  const fontSettling = !isRawSkeleton && Boolean(targetLockKey) && gate.key !== targetLockKey;
  const holdPreviousEdition = fontSettling
    && rawShowEdition
    && gate.showEdition
    && gate.viewKey === viewKey
    && Boolean(gate.edition)
    && sameBriefEdition(gate.edition, rawEdition);
  const fontSkeleton = isRawSkeleton || (fontSettling && !holdPreviousEdition);

  const shownPreferChinese = holdPreviousEdition ? gate.preferChinese : preferChinese;
  const showEdition = holdPreviousEdition ? true : (!fontSkeleton && rawShowEdition);
  const fontFallback = holdPreviousEdition
    ? gate.fallback
    : fontSkeleton
      ? !areBriefFontsReady(collectStaticBriefFontRequests('', { mobile, showCredits: false }))
      : gate.fallback;

  const rawTargetReady = !fontSkeleton && !holdPreviousEdition && rawShowEdition && !gate.fallback
    ? areBriefFontsReady(targetReqs)
    : true;
  const edition = holdPreviousEdition
    ? (gate.fallback
      ? rawEdition
      : projectReadyBriefEdition(gate.edition, rawEdition, { preferChinese: gate.preferChinese, mobile }))
    : (rawShowEdition && !fontSkeleton && !gate.fallback && !rawTargetReady)
      ? projectReadyBriefEdition(gate.edition, rawEdition, { preferChinese: shownPreferChinese, mobile })
      : rawEdition;

  const latestTargetRef = useRef({
    reqs: targetReqs,
    preferChinese,
    mobile,
    rawShowEdition,
    rawEdition,
    viewKey,
  });
  useLayoutEffect(() => {
    latestTargetRef.current = {
      reqs: targetReqs,
      preferChinese,
      mobile,
      rawShowEdition,
      rawEdition,
      viewKey,
    };
  });

  useEffect(() => {
    if (!fontSettling || !targetLockKey) return undefined;
    const controller = new AbortController();
    let cancelled = false;
    const initialSnapshot = latestTargetRef.current;
    settleBriefFonts(initialSnapshot.reqs, {
      budgetMs: BRIEF_FONT_BUDGET_MS,
      signal: controller.signal,
    }).then((mode) => {
      if (cancelled) return;
      const latest = latestTargetRef.current;
      const latestReady = areBriefFontsReady(latest.reqs);
      const initialReady = mode === 'ready' && areBriefFontsReady(initialSnapshot.reqs);
      const canProjectFromInitial = !latestReady
        && initialReady
        && latest.rawShowEdition
        && initialSnapshot.rawShowEdition
        && sameBriefEdition(initialSnapshot.rawEdition, latest.rawEdition);
      const ready = latestReady || canProjectFromInitial;
      const baselineEdition = !latest.rawShowEdition
        ? null
        : canProjectFromInitial
          ? projectReadyBriefEdition(initialSnapshot.rawEdition, latest.rawEdition, {
            preferChinese: latest.preferChinese,
            mobile: latest.mobile,
          })
          : latest.rawEdition;
      setGate({
        key: targetLockKey,
        fallback: !ready,
        preferChinese: latest.preferChinese,
        edition: baselineEdition,
        showEdition: latest.rawShowEdition,
        viewKey: latest.viewKey,
      });
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [fontSettling, targetLockKey]);

  useEffect(() => {
    if (fontSettling || !rawShowEdition || gate.key !== targetLockKey) return undefined;
    let cancelled = false;
    if (gate.fallback) {
      if (gate.edition !== rawEdition) {
        Promise.resolve().then(() => {
          if (cancelled) return;
          setGate((prev) => (prev.key === targetLockKey && prev.edition !== rawEdition ? { ...prev, edition: rawEdition } : prev));
        });
      }
      return () => { cancelled = true; };
    }
    if (!rawTargetReady) {
      warmBriefFonts(targetReqs).then((ok) => {
        if (cancelled || !ok) return;
        setGate((prev) => (prev.key === targetLockKey ? { ...prev, edition: rawEdition } : prev));
        setFontWarmTick((n) => n + 1);
      });
    } else if (gate.edition !== rawEdition) {
      Promise.resolve().then(() => {
        if (cancelled) return;
        setGate((prev) => (prev.key === targetLockKey && prev.edition !== rawEdition ? { ...prev, edition: rawEdition } : prev));
      });
    }
    return () => { cancelled = true; };
  }, [fontSettling, rawShowEdition, gate.key, gate.fallback, gate.edition, targetLockKey, rawTargetReady, targetReqs, rawEdition]);

  useEffect(() => {
    if (!fontFallback || targetReqs.length === 0) return;
    warmBriefFonts(targetReqs);
  }, [fontFallback, targetReqs]);

  // 返回落位:条目进 DOM 的同一提交里把卷动位置放回去(layout effect,不闪一帧顶部),
  // 刚读过的那条短暂高亮;只消费一次,之后本次挂载内换期照常回顶。
  const cardsReady = !fontSkeleton && showEdition && (edition?.items?.length || 0) > 0;
  // 早报到场(issue #301 第四批,入场清单之一):这次载入里早报第一次有内容的那一刻播三拍;之后换日期、从别的视图回来都不再播
  // (那是切视图)。只在桌面读者面;一次性由 spatialMotion 里的标记把关。
  useLayoutEffect(() => {
    if (mobile || !cardsReady) return;
    const sheet = sheetRef.current;
    enterBrief(sheet, sheet?.closest('.reader-shell')?.querySelector('.reader-vrail') || null);
  }, [mobile, cardsReady]);
  // 换版的后一半:新版面放上去的这次提交里,撤掉旧版面淡出留下的终帧,新版面淡入并上移。
  // 排在「到场」之后——这次提交若正好是早报第一次有内容,三拍先占了,这里就不再叠一层
  useLayoutEffect(() => {
    const done = swap.settle();
    if (!done) return;
    done.animations.forEach((animation) => animation.cancel());
    if (done.applied) swapInBrief(sheetRef.current);   // 放上去的那一件被撤了(读者自己切了日期):只收尾,不演
  }, [swapTick, swap]);
  useLayoutEffect(() => {
    const r = restoreRef.current;
    if (!r || !cardsReady) return undefined;
    restoreRef.current = null;
    const sheet = sheetRef.current;
    // 跨版式交接按比例落(两种版式的版面高不同);外出返回按像素
    if (sheet) sheet.scrollTop = r.progress != null ? r.progress * Math.max(0, sheet.scrollHeight - sheet.clientHeight) : (r.scrollTop || 0);
    if (r.itemId == null) return undefined;
    setFlashId(r.itemId);
    const timer = window.setTimeout(() => setFlashId(null), 1800);
    return () => window.clearTimeout(timer);
  }, [cardsReady]);

  // 换版式卸载时交出位置(审计 M-36):读到的比例在滚动时记下——浏览器会先按新宽度重排旧视图、把滚动位置夹没,
  // 卸载那一刻再量就晚了,所以只认版式还没翻过去时的滚动(与 ReaderWorkspace 的列表 / 正文位置同一条规矩);
  // 媒体查询已经翻过去(compactLayoutMatches() 与本页的 mobile 不一致)才算换版式,这时交出 {date, revision, progress}
  const progressRef = useRef(0);
  const recordProgress = (event) => {
    const allowed = typeof placeKeeper?.canRecordScroll === 'function'
      ? placeKeeper.canRecordScroll()
      : compactLayoutMatches() === mobile;
    if (!allowed) return;
    const sheet = event.currentTarget;
    progressRef.current = sheet.scrollTop / Math.max(1, sheet.scrollHeight - sheet.clientHeight);
  };
  useLayoutEffect(() => () => {
    if (!placeKeeper) return;
    const swapping = typeof placeKeeper.isSwapping === 'function'
      ? placeKeeper.isSwapping(mobile)
      : compactLayoutMatches() !== mobile;
    if (!swapping) return;
    placeKeeper.keep({ date: selRef.current.date, revision: selRef.current.revision, progress: progressRef.current });
  }, [placeKeeper, mobile]);

  const closeHistory = useCallback(() => setHistOpen(false), []);
  // 读者自己挑了日期 / 版次:还没执行的「回页首换成当前版」作废(它晚 150ms 才落,不能把读者刚选的盖回去)
  const pickDay = (key) => {
    swap.drop('view');
    bumpChoiceEpoch();
    setSel({ date: key === todayKey ? null : key, revision: null });
    setHistOpen(false);
  };
  const pickRevision = (revision) => {
    swap.drop('view');
    bumpChoiceEpoch();
    setSel((prev) => ({ ...prev, revision }));
    setHistOpen(false);
  };
  // 手机底页月历:点单版的日子 = 那天最新一版;多版的日子在月历下方选版次(可以不是正在看的那天)
  const pickEdition = (key, revision) => {
    swap.drop('view');
    bumpChoiceEpoch();
    setSel({ date: key === todayKey ? null : key, revision: revision ?? null });
    setHistOpen(false);
  };

  // 首登引导「稍后再说」:专用端点只做引导完成的条件迁移、不碰兴趣集合(此前 GET+整集 PUT 会把另一
  // 标签页刚保存的兴趣整集覆盖——codex 检视 P2);发出前先等本标签页排队中的兴趣保存落定,否则先于
  // 卸载时排入的 PUT 完成引导会永久错过首次兴趣重编。读者若已自动保存过兴趣,后端会就地重编,
  // 响应 brief_rebuild_status 非空时立即重拉今日与历史,别让已挂载的早报停在旧版
  const [skipping, setSkipping] = useState(false);
  const handleSkipOnboarding = async () => {
    setSkipping(true);
    try {
      await flushPendingInterestSaves();
      const res = await completeInterestOnboarding();
      onOnboardingCompleted?.();
      const rebuildStatus = res?.brief_rebuild_status ?? null;
      if (rebuildStatus) {
        const toast = rebuildToast(rebuildStatus);
        if (toast) showToast?.(toast.text, toast.kind);
        setSel({ date: null, revision: null });
        await Promise.all([loadToday({ force: true }), loadHistory()]);
      }
    } catch (err) {
      showToast?.(err.message || '操作失败，请重试', 'error');
    } finally {
      setSkipping(false);
    }
  };

  // ── 分组 / 板块内分数降序补排 / 头条抽取:与 briefFontGate 共用单一事实来源(Codex R1 F8) ──
  const { grouped, headline, acts, headSection } = useMemo(() => groupBriefEdition(edition), [edition]);

  // 社交条目(codex 检视 P2):社交容器是整幅卡片流,没有「选中一条」的落点——openArticleById
  // 只会切到该源的流而非那条推文,返回带也不出。推文本体即原链:点开直接开原链;
  // 返回带的「早报下一条」序列只收阅读窗能落位的条目,社交条目不入序列。
  const isSocialRow = (row) => {
    const snapshot = row?.snapshot || {};
    return sourceMap[snapshot.source_id]?.shape === 'social' || snapshot.content_type === 'social_post';
  };
  // 原链回退:同步路径(点击手势内)开新窗;await 站内请求之后的路径用户激活可能已过期,
  // window.open 会被当弹窗拦下(noopener 下返回值恒 null,拦没拦无从探测),改当前页跳转(codex 检视 P2)
  const openExternal = (snapshot, { afterAwait = false } = {}) => {
    const url = snapshot?.source_url;
    if (!url) { showToast?.('这条内容已不在库中', 'error'); return; }
    if (afterAwait) window.location.assign(url);
    else window.open(url, '_blank', 'noopener,noreferrer');
  };

  const openOriginEvent = (target, item) => {
    if (!onOpenEvent || !target?.event_id) return;
    onOpenEvent(target, {
      kind: 'brief',
      date: selDate,
      revision: edition?.revision ?? null,
      scrollTop: sheetRef.current?.scrollTop || 0,
      itemId: item?.id ?? item?.position ?? null,
    });
  };

  const openItem = async (item) => {
    const snapshot = item.snapshot || {};
    if (isSocialRow(item) && snapshot.source_url) {
      supersedePendingOpen?.(); // 之前点的内链条目若仍在途,作废它,别让迟到响应把早报换成那篇
      window.open(snapshot.source_url, '_blank', 'noopener,noreferrer');
      return;
    }
    if (item.article_id && onOpenArticle) {
      // 序列按页面显示序(头条 + 板块顺序 + 板块内分数序),「早报下一条」才与读者眼前的顺序一致
      const sequence = [...(headline ? [headline] : []), ...acts.flatMap((group) => group.items)]
        .filter((row) => row.article_id && !isSocialRow(row))
        .map((row) => ({
          id: row.id ?? row.position,
          article_id: row.article_id,
          title: row.snapshot?.title || '',
          // 「早报下一条」提示同样按标题偏好选快照里的中文译名或原题(issue #218)
          title_zh: row.snapshot?.title_zh || null,
          source_url: row.snapshot?.source_url || '',
        }));
      const opened = await onOpenArticle(item.article_id, {
        date: selDate,
        revision: edition?.revision ?? null,
        scrollTop: sheetRef.current?.scrollTop || 0,
        itemId: item.id ?? item.position,
        label: `${dateTextOf(selDate)}${isToday ? ' · 今天' : ''}`,
        sequence,
        index: sequence.findIndex((row) => row.article_id === item.article_id),
      });
      // false=站内已取不到(退订自定源 / 源被隐藏后 404),退到快照原链(codex 检视 P2);
      // null=被更晚的点击盖过,什么都不做
      if (opened === false) openExternal(snapshot, { afterAwait: true });
      return;
    }
    supersedePendingOpen?.();
    openExternal(snapshot);
  };

  // 重大事件与深度阅读 / 播客精选额外于精选之上(前者可能来自订阅外),「N 篇精选」只数用户自己那份新闻精选;
  // v3.54 选篇统计编排时一次写入(历史版本无值则事实句省略「M 篇里」)。全部取正在看的这一期自己的快照(utils/briefStats)
  const {
    items, ownItems, readCount, listenCount, valueCount, interestCount, externalHits,
    stats, scopeCount, interestOnly, followedCount, mergedCount, ratioUnfillable,
  } = useMemo(() => briefSelectionCounts(edition), [edition]);

  // 手机档长按 → 文章动作单(MobileReader 复用 buildArticleMenuItems);没有 article_id 的条目不出
  const anchorKeyOf = (item) => `brief:${item.id ?? item.position}`;
  const openItemMenu = (item) => {
    const source = sourceMap[item.snapshot?.source_id];
    const article = briefMenuArticle(item, source);
    if (!article || !onItemMenu) return;
    onItemMenu(article, {
      anchorKey: anchorKeyOf(item),
      preview: <BriefPeek item={item} source={source} fontFallback={fontFallback} preferChinese={shownPreferChinese} />,
    });
  };
  const pressBind = useLongPress(openItemMenu);
  const pressOf = (item) => (mobile && onItemMenu && item.article_id ? pressBind(item) : null);
  const anchoredOf = (item) => mobile && menuAnchorKey != null && menuAnchorKey === anchorKeyOf(item);
  // 带着旧版本号回到今天(从正文返回时留的位置),而那一版已经被换下:照旧显示、位置不动,读者在页首(或回到页首)时换成当前这一版。
  // 「被换下」按今天的事实判(utils/briefSwap.isReplacedView),不看那一版详情里的状态——详情可能是它被换下之前取的
  const replacedView = isReplacedView({ isToday, usesToday, todayStatus, revision: sel.revision });
  const replacedViewRef = useRef(replacedView);
  useEffect(() => { replacedViewRef.current = replacedView; });
  const leaveReplacedView = useCallback(() => {
    if (!replacedViewRef.current) return;
    replacedViewRef.current = false;   // 滚动事件是连着来的:只换这一次
    softSwap('view', () => setSel({ date: null, revision: null }));
  }, [softSwap]);
  // 落位之后本来就停在页首(从头条点进正文再回来)、或在页首时今天换了版:没有滚动事件可等,这里直接换
  useEffect(() => {
    if (!replacedView || fontSkeleton) return;
    if ((sheetRef.current?.scrollTop || 0) <= TOP_SLOP) leaveReplacedView();
  }, [replacedView, fontSkeleton, leaveReplacedView]);
  const noteScroll = (event) => {
    const top = event.currentTarget.scrollTop;
    readingRef.current = usesTodayRef.current && top > TOP_SLOP;
    if (top > TOP_SLOP) return;
    releaseHeldToday();
    leaveReplacedView();
  };
  // 目录不等第一次滚动:板块真的画出来了(showEdition)、换期(viewKey)、板块变化时先同步一次——
  // 短海报下第一个板块一开始就在视口里;往期详情先到而今天那份还在加载时,板块要等 loading 结束才出现
  const actKeys = acts.map((group) => group.key).join('|');
  useEffect(() => {
    if (mobile || !showEdition || !actKeys) return undefined;
    window.clearTimeout(tocPinRef.current);
    tocPinRef.current = 0;
    const id = requestAnimationFrame(syncToc);
    return () => cancelAnimationFrame(id);
  }, [mobile, showEdition, viewKey, actKeys, syncToc]);

  const n = (value) => <b>{value}</b>;
  const valueText = valueCount > 0 && (
    <>
      另有{readCount > 0 && <> {n(readCount)} 篇深度阅读</>}
      {readCount > 0 && listenCount > 0 && '、'}
      {listenCount > 0 && <> {n(listenCount)} 集播客</>}
    </>
  );

  // ── 入选事实句(v3.54 §3,原编排说明行):降级只说新闻那份(issue #178 第三波) ──
  // 看往期时说「这一天」(issue #230 批 4a,批 3b 观察;与「这一天没有命中你兴趣的内容」一致),今天那期才说「今天」
  const dayWord = isToday ? '今天' : '这一天';
  let fact = null;
  if (showEdition) {
    const scopeText = scopeCount > 0 ? <> {n(scopeCount)} 个订阅来源</> : '订阅来源';
    if (edition.degraded_reason && valueCount > 0) {
      const head = interestOnly
        ? <>{`${dayWord}没有命中你兴趣的新闻`}{followedCount ? <>（{n(followedCount)} 个兴趣）</> : null}</>
        : `${dayWord}${ratioUnfillable ? '缺少用于补齐的非兴趣新闻' : '没有达到入选标准的新闻'}`;
      fact = ownItems.length > 0
        ? <>{head}，「订阅源最新更新」是{scopeText}的最新内容，不计入正式精选；{valueText}</>
        : <>{head}，{valueText}</>;
    } else if (edition.degraded_reason) {
      fact = interestOnly
        ? <>{`${dayWord}没有命中你兴趣的新内容`}{followedCount ? <>（{n(followedCount)} 个兴趣）</> : null}</>
        : <>{`${dayWord}${ratioUnfillable ? '缺少用于补齐的非兴趣内容' : '没有达到入选标准的内容'}`}，以下是{scopeText}的最新更新，不计入正式精选</>;
    } else if (interestOnly) {
      fact = (
        <>
          你还没有订阅来源，本期只按你的{followedCount ? <> {n(followedCount)} 个</> : null}兴趣编排
          {stats?.candidate_count != null && <> · {n(stats.candidate_count)} 篇里</>}选出 {n(ownItems.length)} 篇
          {mergedCount > 0 && <>，同事件合并 {n(mergedCount)} 篇</>}
        </>
      );
    } else {
      fact = (
        <>
          {guest ? '从默认订阅的' : '从你订阅的'} {n(scopeCount)} 个来源{followedCount ? <>和 {n(followedCount)} 个兴趣</> : null}
          {stats?.candidate_count != null && <> · {n(stats.candidate_count)} 篇里</>}选出 {n(ownItems.length)} 篇
          {interestCount > 0 && <>，{n(interestCount)} 篇命中你的兴趣{externalHits > 0 && <>（{n(externalHits)} 篇来自订阅外）</>}</>}
          {mergedCount > 0 && <>，同事件合并 {n(mergedCount)} 篇</>}
          {valueText && <>；{valueText}</>}
        </>
      );
    }
  }

  // ── 眉头下的状态提示(原编排说明行尾句,一次只显一条:排队 > 未完成 > 已更新) ──
  // 眉头下的一行只剩游客的登录引导:未就绪 / 兴趣或订阅已更新 / 排队重编那三种提示随重编入口一起取消(issue #343)
  let notice = null;
  if (showEdition && guest) {
    notice = {
      cls: '',
      body: (
        <>
          <span className="guest-chip">游客版</span>按默认订阅编排 ·
          <button type="button" className="bp-notice-act" onClick={() => onGuestLogin?.()}>登录后按你的订阅与兴趣编排</button>
        </>
      ),
    };
  }

  const act = interestOnly
    ? { label: '去发现来源', onClick: onManageSubscriptions }
    : { label: followedCount ? '调整兴趣' : '设置兴趣', onClick: onManageInterests || onManageSubscriptions };

  // ── 海报的头条位:状态块 / 头条 / 降级说明 ──
  const stateBlock = (title, { meta = null, actions = null, tone = '', icon = null, role } = {}) => (
    <div className={`bp-state ${tone}`} role={role} aria-live={role === 'status' ? 'polite' : undefined}>
      <p className="bp-state-title">{icon}{title}</p>
      {meta && <p className="bp-state-meta">{meta}</p>}
      {actions && <div className="bp-actions">{actions}</div>}
    </div>
  );
  const browseBtn = onBrowse && (
    <button type="button" className="bp-btn" onClick={onBrowse}>先去看文章</button>
  );
  let posterBody;
  if (fontSkeleton) {
    posterBody = <PosterSkeleton />;
  } else if (error && isToday) {
    posterBody = stateBlock(staticTitle, {
      tone: 'is-error',
      role: 'alert',
      actions: <button type="button" className="bp-btn" onClick={() => { setLoading(true); loadToday({ ensure: true }).finally(() => setLoading(false)); }}>重试</button>,
    });
  } else if (isToday && todayStatus === 'empty_subscriptions') {
    posterBody = stateBlock(staticTitle, {
      meta: '订阅几个来源，或者告诉哆啦美你关心什么，明早就有第一份早报',
      actions: (
        <>
          <button type="button" className="bp-btn is-primary" onClick={onManageSubscriptions}>订阅来源</button>
          {onManageInterests && <button type="button" className="bp-btn" onClick={onManageInterests}>设置兴趣</button>}
        </>
      ),
    });
  } else if (live) {
    posterBody = stateBlock(staticTitle, {
      role: 'status',
      icon: <Loader2 className="animate-spin" aria-hidden="true" />,
    });
  } else if (!usesToday && detail.error) {
    posterBody = stateBlock(staticTitle, { tone: 'is-error', role: 'alert' });
  } else if (status === 'failed') {
    // 只说没有完成、给一条去处;edition.error 是内部错误码(generation_failed 之类),不上读者面
    posterBody = stateBlock(staticTitle || (isToday ? '今日早报没有完成' : '这一版没有完成'), {
      tone: 'is-error',
      actions: browseBtn || null,
    });
  } else if (!edition) {
    posterBody = stateBlock(staticTitle);
  } else if (grouped.length === 0) {
    posterBody = stateBlock(
      emptyEditionTitleOf({ interestOnly, isToday, guest }),
      {
        actions: (
          <>
            <button type="button" className="bp-btn" onClick={onManageSubscriptions}>{interestOnly ? '去发现来源' : '管理订阅'}</button>
            {isToday && browseBtn}
          </>
        ),
      },
    );
  } else if (headline && mobile) {
    const headWhy = whyOf(headline, headline.snapshot || {});
    posterBody = (
      <MobileHeadline
        interestProps={interestProps}
        item={headline}
        guideProps={guideProps}
        kicker={headline.selection_lane === 'breaking' ? `头条 · ${headWhy.text}` : `头条 · ${headSection}`}
        source={sourceMap[headline.snapshot?.source_id]}
        flash={flashId != null && (headline.id ?? headline.position) === flashId}
        onOpen={openItem}
        onOpenEvent={onOpenEvent ? openOriginEvent : null}
        onSubscribeSource={onSubscribeSource}
        press={pressOf(headline)}
        anchored={anchoredOf(headline)}
        preferChinese={shownPreferChinese}
      />
    );
  } else if (headline) {
    const headWhy = whyOf(headline, headline.snapshot || {});
    posterBody = (
      <Headline
        interestProps={interestProps}
        item={headline}
        guideProps={guideProps}
        kicker={headline.selection_lane === 'breaking' ? headWhy.text : headSection}
        source={sourceMap[headline.snapshot?.source_id]}
        flash={flashId != null && (headline.id ?? headline.position) === flashId}
        restCount={items.length - 1}
        onOpen={openItem}
        onOpenEvent={onOpenEvent ? openOriginEvent : null}
        onSubscribeSource={onSubscribeSource}
        favoriteIds={favoriteIds}
        onToggleFavorite={onToggleFavorite}
        preferChinese={shownPreferChinese}
      />
    );
  } else {
    // 降级版面:不设头条,头条位如实说明
    posterBody = (
      <div className="bp-head is-note">
        <p className="bp-kicker">{ownItems.length > 0 ? '最新更新' : (isToday ? '今日早报' : '这一天的早报')}</p>
        <h1 className="bp-title is-note">
          {degradedHeadlineTitleOf({ interestOnly, ratioUnfillable, isToday })}
        </h1>
      </div>
    );
  }

  // 首登引导横幅(issue #56 方案 B):与发现页兴趣段的 .interest-onb 同一形制,挂在海报之上——
  // 先给内容再邀请投入;不锁页,「稍后再说」即永久收起
  const onboardingBanner = onboarding && (
    <div className="interest-onb brief-onb" role="region" aria-label="初始设置">
      <div className="interest-onb-main">
        <p className="interest-onb-text">这是你的第一份早报。</p>
      </div>
      <div className="brief-onb-acts">
        <button type="button" className="interest-btn" disabled={skipping} onClick={handleSkipOnboarding}>稍后再说</button>
        {onSetupInterests && <button type="button" className="interest-btn is-primary" disabled={skipping} onClick={onSetupInterests}>设置兴趣</button>}
      </div>
    </div>
  );

  const multiRev = selDay.revisions.length > 1;
  const topNote = showEdition
    ? [
      edition.generated_at ? `${clockOf(edition.generated_at)} 编排` : null,
      multiRev && edition.revision ? `第 ${edition.revision} 版` : null,
    ].filter(Boolean).join(' · ')
    : '';
  // 眼前这一版马上要被换掉(读者刚改了兴趣或订阅):编排时刻的位置改说「正在编排」,换上新版后回到新的时刻
  const refreshing = usesToday && showEdition && isBriefRefreshing(today);

  const poster = (
    <section className={`bp-poster ${headline && showEdition ? 'has-head' : ''}`} aria-label="头条">
      <div className="bp-light" aria-hidden="true" />
      <div className="bp-wrap">
        {onboardingBanner}
        {!mobile && (
        <div className="bp-top">
          <p className="bp-eyebrow">
            <b>早报</b>
            <i aria-hidden="true" />
            <span>{dateTextOf(selDate)} {weekdayOf(selDate)}{isToday ? ' · 今天' : ''}</span>
          </p>
          <div className="bp-top-r">
            {(refreshing || topNote) && (
              <span className={`bp-top-note ${refreshing ? 'is-live' : ''}`} role={refreshing ? 'status' : undefined}>
                {refreshing ? <><Loader2 className="animate-spin" aria-hidden="true" />正在编排</> : topNote}
              </span>
            )}
            <button
              ref={histTriggerRef}
              type="button"
              className="bp-hist"
              aria-haspopup="dialog"
              aria-expanded={histOpen}
              onClick={() => setHistOpen((open) => !open)}
            >
              <CalendarDays aria-hidden="true" />
              往期
              <ChevronDown className="bp-hist-caret" aria-hidden="true" />
            </button>
            {!isToday && (
              <button type="button" className="bp-lbtn" onClick={() => pickDay(todayKey)} aria-label="回到今天" title="回到今天">
                <Undo2 aria-hidden="true" />
                <span className="bp-lbtn-label">回到今天</span>
              </button>
            )}
            {histOpen && (
              <BriefHistoryCalendar
                days={days}
                todayKey={todayKey}
                selDate={selDate}
                selRevision={edition?.revision ?? selRevision}
                live={live}
                onPickDay={pickDay}
                onPickRevision={pickRevision}
                onClose={closeHistory}
                triggerRef={histTriggerRef}
              />
            )}
          </div>
        </div>
        )}
        {notice && <p className={`bp-notice ${notice.cls}`} role="status">{notice.body}</p>}
        {posterBody}
      </div>
    </section>
  );

  const credits = !fontSkeleton && (fact || pastDays.length > 0) && (
    <section className="bp-credits" aria-label="本期编排">
      <h2 className="bp-credits-title">本期编排</h2>
      <dl>
        {showEdition && (
          <>
            <dt>编排</dt>
            <dd>
              <b className="ai-grad-text bp-by">哆啦美</b>
              {' · '}{dateTextOf(selDate)}{edition.generated_at ? ` ${clockOf(edition.generated_at)}` : ''}
              {edition.revision ? ` · 第 ${edition.revision} 版` : ''}
              {/* 「降级生成」只指选篇降级(内容不足退到最新更新);来源 / 分析未就绪由眉头下的提示行说明 */}
              {edition.degraded_reason ? ' · 降级生成' : ''}
            </dd>
          </>
        )}
        {fact && (
          <>
            <dt>入选</dt>
            <dd>
              {fact}
              {act.onClick && (
                <button type="button" className="bp-credits-act" onClick={act.onClick}>
                  {act.label}
                  <ArrowUpRight aria-hidden="true" />
                </button>
              )}
            </dd>
          </>
        )}
        {pastDays.length > 0 && (
          <>
            <dt>往期</dt>
            <dd>
              <span className="bp-chips">
                {pastDays.map((day) => (
                  <button key={day.key} type="button" className="bp-chip" onClick={() => pickDay(day.key)}>
                    {dayNameOf(day.key, todayKey)}
                  </button>
                ))}
              </span>
            </dd>
          </>
        )}
      </dl>
    </section>
  );

  // 手机页头(issue #230 第 2 批,拍板 31 B):一行 = 头像 ·「早报」· 日期钮(就是往期入口,点开月历)· 看往期时的「回到今天」(重编钮随 issue #343 取消);
  // 原眉头「早报 — 日期」与「· 今天」去掉;看往期时日期钮写那一天,右侧换「回到今天」。「第 N 版」只在月历与文末「本期编排」。
  // 往期 = 底页月历(批 3b,拍板 12;BriefHistorySheet,portal 到 body)。
  const dayText = `${dateTextOf(selDate)} ${weekdayOf(selDate)}`;
  const mobileHead = mobile && (
    <MobileHeader
      lead={mobileLead}
      title={<HeadTitle>早报</HeadTitle>}
      actions={(
        <div className="m-brief-acts">
          <button
            ref={histTriggerRef}
            type="button"
            className="m-pill m-hist"
            aria-haspopup="dialog"
            aria-expanded={histOpen}
            aria-label={`往期早报，正在看 ${dayText}${refreshing ? '，正在编排' : ''}`}
            onClick={() => setHistOpen((open) => !open)}
          >
            <span className="m-pill-in">
              {refreshing ? <Loader2 className="animate-spin" aria-hidden="true" /> : <CalendarDays aria-hidden="true" />}
              {refreshing ? '正在编排' : dayText}
            </span>
          </button>
          {!isToday && (
            <button type="button" className="m-pill m-today" onClick={() => pickDay(todayKey)}>
              <span className="m-pill-in"><Undo2 aria-hidden="true" />回到今天</span>
            </button>
          )}
          {histSession > 0 && (
            <BriefHistorySheet
              key={histSession}
              open={histOpen}
              days={days}
              todayKey={todayKey}
              selDate={selDate}
              selRevision={edition?.revision ?? selRevision}
              live={live}
              onPickEdition={pickEdition}
              onClose={closeHistory}
            />
          )}
        </div>
      )}
    />
  );

  return (
    <TitleFontModeContext.Provider value={fontFallback ? 'fallback' : 'ready'}>
    {mobileHead}
    <section
      className={`bp-sheet ${mobile ? 'is-mobile' : ''}${fontFallback ? ' is-font-fallback' : ''}`}
      aria-label="我的早报"
      ref={sheetRef}
      onScroll={mobile
        ? (event) => { recordProgress(event); noteScroll(event); }
        : (event) => { recordProgress(event); noteScroll(event); syncToc(); }}
    >
      {poster}
      <div className="bp-wrap">
        {/* 吸顶目录(桌面):板块名 + 条数。条数只写在这里,板块头不再重复 */}
        {!mobile && showEdition && acts.length > 1 && (
          <nav className="bp-toc" aria-label="本期板块">
            {acts.map((group) => (
              <button
                key={group.key}
                type="button"
                className={`bp-toc-link ${activeAct === group.key ? 'is-on' : ''}`}
                aria-current={activeAct === group.key ? 'true' : undefined}
                onClick={() => jumpToAct(group.key)}
              >
                {group.key}<b>{group.items.length}</b>
              </button>
            ))}
          </nav>
        )}
        {showEdition && acts.map((group) => (
          <section key={group.key} className="bp-act" aria-label={group.key} data-act={group.key}>
            <div className="bp-act-head">
              <h2 className="bp-act-name">{group.key}</h2>
              {(mobile || acts.length <= 1) && <p className="bp-act-count">{group.items.length} 条</p>}
            </div>
            <div className="bp-items">
              {group.items.map((item) => (
                <BriefItem
                  interestProps={interestProps}
                  key={item.id || item.position}
                  item={item}
                  guideProps={guideProps}
                  source={sourceMap[item.snapshot?.source_id]}
                  flash={flashId != null && (item.id ?? item.position) === flashId}
                  onOpen={openItem}
                  onOpenEvent={onOpenEvent ? openOriginEvent : null}
                  onSubscribeSource={onSubscribeSource}
                  favoriteIds={favoriteIds}
                  onToggleFavorite={onToggleFavorite}
                  mobile={mobile}
                  press={pressOf(item)}
                  anchored={anchoredOf(item)}
                  preferChinese={shownPreferChinese}
                />
              ))}
            </div>
          </section>
        ))}
        {credits}
      </div>
    </section>
    </TitleFontModeContext.Provider>
  );
}
