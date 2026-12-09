import { memo } from 'react';
import { BookOpenText, Headphones, Loader2, Star } from 'lucide-react';
import CurrentInterestMatches from './CurrentInterestMatches';
import LogoMark from './LogoMark';
import PodcastCover from './PodcastCover';
import { Eq } from './player/PlayerGlyphs';
import { resolveCompany } from '../sourceTaxonomy';
import { excerptOf } from '../utils/readerText';
import { displayTitle } from '../utils/titleDisplay';
import { useTitlePreference } from '../hooks/useTitlePreference';
import { useEvenRows } from '../hooks/useEvenRows';
import { highlightMatch } from '../utils/highlight';
import { dayLabelOf } from '../utils/readerTime';
import { formatPublishDateTime, formatReaderDate, formatRelativeTime } from '../utils/datetime';
import { formatPodcastDuration, podcastListAvailabilityMeta, podcastOf } from '../utils/podcast';
import { isCompactKind, kindChipLabel } from '../utils/contentKind';
import {
  analysisStatusMeta,
  podcastReaderBasisText,
  primaryScoreOf,
  rowTierOf,
  scoreDisclaimer,
  scoreTierClass,
} from '../utils/analysis';

// 桌面壳(ReaderTab)与移动壳(MobileReader / MobileSubsFlow / MobileArticlePage / EntryPeek)
// 共用的列表条目行与骨架屏(issue #358 Wave P1 拆入中性共享模块,避免移动壳静态拉入整份桌面四栏 ReaderTab)。

// 条目卡：首行短条 + 标题条 + 摘要条（形状贴近 .reader-entry）
// count/delayed 可调:初次加载走 5 条 + 150ms 延迟显现(快路径不闪);
// 无限滚动追加走少量、即时(已在触发点,给即时反馈)。
// card(issue #230 批 4c):手机壳传 'article' | 'podcast',画成夜航卡形(mobile.css .m-skel-card);桌面不传,DOM 不变。
export function ArticleCardsSkeleton({ count = 5, delayed = true, card = '' }) {
  const cards = [
    { title: 'w-3/4', excerpt: 'w-1/2' },
    { title: 'w-5/6', excerpt: 'w-2/3' },
    { title: 'w-2/3', excerpt: 'w-3/5' },
    { title: 'w-4/5', excerpt: 'w-1/2' },
    { title: 'w-3/5', excerpt: 'w-2/3' },
  ].slice(0, count);
  if (card) {
    return (
      <div className={`m-skel-cards${delayed ? ' skeleton-delay' : ''}`} aria-hidden="true">
        {cards.map((c, i) => (
          <div key={i} className={`m-skel-card${card === 'podcast' ? ' is-podcast' : ''}`}>
            {card === 'podcast' && <div className="skeleton m-skel-cover" />}
            <div className="m-skel-copy">
              <div className="skeleton m-skel-meta" />
              <div className={`skeleton m-skel-title ${c.title}`} />
              <div className={`skeleton m-skel-line ${c.excerpt}`} />
            </div>
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className={delayed ? 'skeleton-delay' : ''} aria-hidden="true">
      {cards.map((c, i) => (
        <div key={i} className="px-3 py-2.5">
          <div className="skeleton h-2.5 w-24" />
          <div className={`skeleton mt-2 h-3.5 ${c.title}`} />
          <div className={`skeleton mt-1.5 h-3 ${c.excerpt}`} />
        </div>
      ))}
    </div>
  );
}

// 阅读窗格正文：若干段落条（真实 meta/标题已在 header 中渲染，此处只占正文位）
export function PaneBodySkeleton() {
  const lines = ['w-full', 'w-full', 'w-11/12', 'w-full', 'w-4/5', 'w-full', 'w-full', 'w-2/3'];
  return (
    <div className="skeleton-delay" aria-hidden="true">
      {lines.map((w, i) => (
        <div key={i} className={`skeleton h-4 ${w} ${i > 0 ? 'mt-3' : ''}`} />
      ))}
    </div>
  );
}

/* 正在播 / 暂停的那一期(issue #199):律动条 + 「播放中 / 已暂停」。状态是状态,不是动作——不画成按钮 */
function NowPlayingTag({ state, ai }) {
  if (!state) return null;
  return (
    <span className="reader-entry-now">
      <Eq live={state === 'playing'} ai={ai} />
      <span>{state === 'playing' ? '播放中' : '已暂停'}</span>
    </span>
  );
}

export const ArticleRow = memo(function ArticleRow({
  article, active, isUnread, isFav, entryPodcast, showLabel, dayKey, searchQuery,
  source, sourceName, onSelect, onPrefetchEnter, onPrefetchLeave, onToggleFavorite,
  onContextMenu, ctxAnchor,
  // issue #27 兴趣即透镜:命中的兴趣标签名(顶行一枚胶囊)/ 订阅外标记(悬停翻「+ 订阅」)
  guest = false,
  interestHit = '', unsubscribed = false, onSubscribeSource = null,
  // issue #199 全局播放条:这一期正在播 / 已暂停('playing' | 'paused' | '');AI 音轨的律动条走渐变两端色
  nowPlaying = '', nowPlayingAi = false,
  // 手机壳(issue #230 批 4a,样页 c-fav):星只是「已收藏」的标记,只画在收藏了的条目上——文章在元信息行分数前,
  // 播客在标题行尾;收藏走长按动作单与正文页。桌面不传
  favIndicator = false,
  // 手机壳(issue #230 批 4c,样页 c-card):条目画成夜航卡(.is-card,版式在 mobile.css「批 4c」段),源标 18。桌面不传
  card = false,
}) {
  // 标题语言(issue #218):偏好开且有可用译名时显示中文标题,否则原题;移动列表复用本行
  const { preferChinese } = useTitlePreference();
  const title = displayTitle(article, preferChinese);
  // 版本更新用紧凑行(单行标题、无摘要),由条目的内容类型决定(issue #178,取代「动态」容器)
  const compact = !entryPodcast && isCompactKind(article);
  const evenRows = useEvenRows();
  const excerpt = compact
    ? ''
    : excerptOf(article.summary_zh || article.content_preview || article.content);
  const kindLabel = kindChipLabel(article);
  const podcast = entryPodcast ? podcastOf(article) : null;
  const podcastAvailability = entryPodcast ? podcastListAvailabilityMeta(podcast) : null;
  const podcastDuration = entryPodcast ? formatPodcastDuration(podcast?.duration_seconds) : '';
  // 分数位显示主分(issue #178 第二波:内容类型决定默认维度,新闻价值 ≥ 8.5 例外);列表不标维度,悬停说明。
  const primaryScore = primaryScoreOf(article);
  const score = primaryScore?.text || '';
  const scoreTier = scoreTierClass(primaryScore?.value);   // issue #54:按分值分档着色
  // 按分值收放(issue #279 第四批,桌面):分高的多给一行摘要,分低的只留标题。搜索时摘要里可能有命中,一律两行;
  // 手机卡片(card)、播客、紧凑行不参与;读者可在设置里改成一律等高
  const rowTier = card || entryPodcast || compact || evenRows || searchQuery ? 'full' : rowTierOf(primaryScore?.value);
  const scoreTitle = primaryScore ? `${primaryScore.label} ${score}。${scoreDisclaimer(primaryScore.key)}` : '';
  const analysisStatus = analysisStatusMeta(article, { podcast: entryPodcast });
  const podcastBasis = entryPodcast ? podcastReaderBasisText(article) : '';
  const podcastScoreTitle = podcastBasis
    ? `${scoreTitle} ${podcastBasis}`
    : scoreTitle;
  // 内容类型(论文 / 教程 / 观点 / 版本更新…):源名后的一个词,资讯不挂(issue #178)。
  // issue #184:列表不再挂主题标签,内容类型也不画框——标签只在阅读窗出现,条目行只回答「谁发的、说了什么、值不值得点开」。
  const kindTag = kindLabel ? <span className="reader-entry-kind">{kindLabel}</span> : null;
  // 收藏星(审计 M-02 / M-35,issue #230 批 4a):不再是嵌在整行 <button> 里的 span[role=button](嵌套交互)。
  // 桌面:星是行里的装饰元素(aria-hidden),点到它由整行的点击分流成「收藏 / 取消收藏」;鼠标悬停浮出、
  // 触屏(pointer: coarse)常显(index.css);键盘与读屏走右键菜单(ContextMenu 键)与阅读窗的收藏钮,行名补一句「已收藏」。
  // 手机(favIndicator):只是标记,见上。
  const favoriteControl = favIndicator
    ? (isFav ? (
      <span className="reader-entry-fav is-on is-mark" aria-hidden="true">
        <Star className="h-[14px] w-[14px]" fill="currentColor" />
      </span>
    ) : null)
    : (
      <span aria-hidden="true" title={isFav ? '取消收藏' : '收藏'} className={`reader-entry-fav ${isFav ? 'is-on' : ''}`}>
        <Star className="h-[15px] w-[15px]" fill={isFav ? 'currentColor' : 'none'} />
      </span>
    );
  const onRowClick = (e) => {
    const hit = e.target instanceof Element ? e.target : null;
    if (!favIndicator && hit?.closest('.reader-entry-fav')) {
      onToggleFavorite(article, e);
      return;
    }
    if (unsubscribed && onSubscribeSource && hit?.closest('.reader-entry-unsub')) {
      e.stopPropagation();
      onSubscribeSource(article.source_id);
      return;
    }
    onSelect(article);
  };
  return (
    <>
      {showLabel && <div className="reader-date-label">{dayLabelOf(dayKey)}</div>}
      <button
        type="button"
        onClick={onRowClick}
        onMouseEnter={() => onPrefetchEnter(article)}
        onMouseLeave={onPrefetchLeave}
        onContextMenu={(e) => onContextMenu(e, article, 'article')}
        data-flip-id={article.id}
        className={`reader-entry ${compact ? 'is-compact' : ''} ${entryPodcast ? 'is-podcast' : ''} ${active ? 'is-active' : ''} ${isUnread ? '' : 'is-read'} ${isFav ? 'is-fav' : ''} ${ctxAnchor ? 'is-ctx-anchor' : ''}${favIndicator ? ' has-fav-mark' : ''}${card ? ' is-card' : ''}${rowTier === 'full' ? '' : ` is-${rowTier}`}`}
      >
        {/* 读态只由标题字重与墨色表达(is-read),不另画未读点(issue #199);读屏补一句「未读」与之对等 */}
        {isUnread && <span className="sr-only">未读，</span>}
        {isFav && <span className="sr-only">已收藏，</span>}
        {entryPodcast ? (
          <span className="reader-podcast-layout">
            <PodcastCover src={podcast?.image_url} className="reader-podcast-cover" />
            <span className="reader-podcast-copy">
              <span className="reader-entry-top">
                <span className="reader-entry-src" title={podcast?.show_title || sourceName}>{podcast?.show_title || sourceName}</span>
                <span
                  className="reader-entry-time"
                  title={card ? formatPublishDateTime(article.publish_date || article.fetched_date) : formatReaderDate(article.publish_date || article.fetched_date, { withYear: true })}
                >
                  {formatRelativeTime(article.publish_date || article.fetched_date, '', { cn: !card })}
                </span>
                {score && (
                  <span className={`reader-entry-score ai-grad-text ${scoreTier}`} title={podcastScoreTitle}>
                    {score}
                    {podcastBasis && <span className="sr-only">（{podcastBasis}）</span>}
                  </span>
                )}
              </span>
              <span className="reader-entry-titlerow">
                <span className="reader-entry-title">{searchQuery ? highlightMatch(title, searchQuery) : title}</span>
                {favoriteControl}
              </span>
              <span className="reader-podcast-meta">
                <NowPlayingTag state={nowPlaying} ai={nowPlayingAi} />
                {podcastDuration && <span className="reader-podcast-duration">{podcastDuration}</span>}
                {article.is_premium_podcast && <span className="podcast-premium-badge">优质播客</span>}
                {podcastAvailability && (
                  <span className="reader-podcast-availability">
                    {podcastAvailability.kind === 'audio'
                      ? <>
                        {podcast?.premium_guide?.blog_ready && <BookOpenText aria-hidden="true" />}
                        <Headphones aria-hidden="true" />
                      </>
                      : podcastAvailability.kind === 'text'
                        ? <BookOpenText aria-hidden="true" />
                        : <Loader2 aria-hidden="true" />}
                    <span>{podcastAvailability.label}</span>
                    {podcastAvailability.kind === 'audio' && podcast?.premium_guide?.blog_ready && (
                      <span className="sr-only">（也可阅读中文导读）</span>
                    )}
                  </span>
                )}
              </span>
            </span>
          </span>
        ) : (
          <>
            <span className="reader-entry-top">
              {source && (
                <span className="reader-entry-logo" aria-hidden="true">
                  <LogoMark company={resolveCompany(source)} size={card ? 's18' : 's15'} emoji={source.icon} />
                </span>
              )}
              <span className="reader-entry-src">{sourceName}</span>
              {/* 订阅外文章(订阅谓词关着的全站范围):源名后 faint「未订阅」,悬停卡片翻成「+ 订阅」——
                  发现的动作发生在阅读现场,不必去发现页 */}
              {/* 同收藏星(批 4a):不再是嵌在整行按钮里的 role=button,点到它由整行的点击分流成「订阅」;读屏补一句「未订阅」 */}
              {unsubscribed && <span aria-hidden="true" className="reader-entry-unsub" title="订阅这个来源" />}
              {unsubscribed && <span className="sr-only">，未订阅</span>}
              {kindTag}
              {/* 命中兴趣:写命中的那个兴趣标签(命中多个取第一个);它是透镜的产物,与开关无关 */}
              {!guest && !Object.hasOwn(article, 'interest_matches') && interestHit && <span className="reader-entry-hit">有你感兴趣的内容</span>}
              <span
                className="reader-entry-time"
                title={card ? formatPublishDateTime(article.publish_date || article.fetched_date) : formatReaderDate(article.publish_date || article.fetched_date, { withYear: true })}
              >
                {formatRelativeTime(article.publish_date || article.fetched_date, '', { cn: !card })}
              </span>
              <NowPlayingTag state={nowPlaying} ai={nowPlayingAi} />
              {favIndicator && favoriteControl}
              {/* 分数(身份线:宋体数字 + AI 渐变分档)推到行尾;分析在途时先以「分析中」占位,落地即换成数 */}
              {score
                ? <span className={`reader-entry-score ai-grad-text ${scoreTier}`} title={scoreTitle}>{score}</span>
                : (analysisStatus && <span className="reader-entry-score is-pending" role="status">分析中</span>)}
            </span>
            <span className="reader-entry-titlerow">
              <span className="reader-entry-title">{searchQuery ? highlightMatch(title, searchQuery) : title}</span>
              {!favIndicator && favoriteControl}
            </span>
            {/* 摘要行:AI 要点摘要(summary_zh)优先——正文截断对英文长文几乎无信息量 */}
            {excerpt && rowTier !== 'low' && <span className="reader-entry-excerpt">{searchQuery ? highlightMatch(excerpt, searchQuery) : excerpt}</span>}
          </>
        )}
        <CurrentInterestMatches article={article} guest={guest} compact />
      </button>
    </>
  );
});
