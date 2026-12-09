import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AtSign, Check, CheckCheck, Circle, Loader2, Repeat2, Search, Sparkles, Star, X } from 'lucide-react';
import LogoMark from './LogoMark';
import { platformLabelOf, resolveCompany } from '../sourceTaxonomy';
import { dayKeyOf, dayLabelOf } from '../utils/readerTime';
import { formatRelativeTime, formatDateTime } from '../utils/datetime';
import { highlightMatch } from '../utils/highlight';
import {
  currentSocialTranslation, socialCachedZh, socialCardView, socialOriginalTexts, socialSignatureOf,
  socialTranslationSources,
} from '../utils/socialTranslate';
import { reposterLabel } from '../utils/socialPost';
import { socialClampCandidate, socialMoreVisible } from '../utils/socialClamp';
import { useClampCut } from '../hooks/useClampCut';
import { useOverlayScrollbar } from '../hooks/useOverlayScrollbar';
import { useTitlePreference } from '../hooks/useTitlePreference';
import { mediaProxyUrl, readerMediaProxyUrl } from '../api';

/* 社交媒体流 —— 阅读器第三容器(shape=social)的呈现形态。
   按 docs/design/dorami-social-quiet.html 样页复刻;设计决策见
   docs/archive/social-x-wave-plan.md 第 3 节。要点:
   · 占「条目列 + 阅读窗」整幅、单列宽卡、全文直出(推文太短,配阅读窗会空旷);
   · 不展示点赞/转发/评论数 —— 抓取时刻的数字是永久快照,三天后仍显示当时数值
     等于主动展示错误信息(字段照常入库,只是不展示);
   · 时间戳即原推链接,右上角只放收藏/标读 —— 本系统对平台只有读权限;
   · 平台角标仅在订阅了 >=2 个平台时挂载(单平台时每卡同一图标是纯噪声)。 */

const parseExt = (article) => {
  try {
    const ext = JSON.parse(article?.extensions_json || '{}');
    return ext && typeof ext === 'object' ? ext : {};
  } catch {
    return {};
  }
};

// X 品牌标(平台角标用)。其它平台后续在此扩展。
function PlatformGlyph({ platform }) {
  if (platform === 'x') {
    return (
      <svg viewBox="0 0 24 24" fill="currentColor" width="9" height="9" aria-hidden="true">
        <path d="M18.9 1.2h3.7l-8 9.2 9.4 12.4h-7.4l-5.8-7.6-6.6 7.6H.5l8.6-9.8L0 1.2h7.6l5.2 6.9zM17.6 20.6h2L6.5 3.3H4.3z" />
      </svg>
    );
  }
  return <AtSign width="9" height="9" aria-hidden="true" />;
}

/* 图片网格:1/2/3/4 张四种布局。图一律经 mediaProxyUrl(媒体库),
   失败时回退原链直连,再失败才隐去 —— 与 ReaderMarkdown 的三层降级同构。 */
function SocialMedia({ urls }) {
  const list = useMemo(() => (Array.isArray(urls) ? urls.filter(Boolean).slice(0, 4) : []), [urls]);
  if (!list.length) return null;
  return (
    <div className={`social-media n${list.length}`}>
      {list.map((url, i) => (
        <SocialMediaItem key={`${url}-${i}`} url={url} />
      ))}
    </div>
  );
}

function SocialMediaItem({ url }) {
  const primarySrc = readerMediaProxyUrl(url);
  const rawProxySrc = mediaProxyUrl(url);
  const [prevPrimary, setPrevPrimary] = useState(primarySrc);
  const [src, setSrc] = useState(primarySrc);
  const [failed, setFailed] = useState(false);
  if (primarySrc !== prevPrimary) {
    setPrevPrimary(primarySrc);
    setSrc(primarySrc);
    setFailed(false);
  }
  const handleError = useCallback(() => {
    setSrc((current) => {
      if (current === primarySrc && rawProxySrc && rawProxySrc !== current && rawProxySrc !== url) {
        return rawProxySrc; // 衍生图异常 → 回退本地原图代理
      }
      if (current !== url && url) return url; // 代理失败 → 原链直连
      setFailed(true);
      return current;
    });
  }, [primarySrc, rawProxySrc, url]);
  if (failed) return <span className="social-media-item is-failed" aria-hidden="true" />;
  return (
    <span className="social-media-item">
      <img src={src} alt="" loading="lazy" decoding="async" onError={handleError} />
    </span>
  );
}

/* 作者头像:真实平台头像优先(经媒体库代理缓存),失败逐级降级到
   原链 → 源的 LogoMark → handle 首字母色块。
   注:v3.12 初版曾决定「不引外链 avatar、一律用 LogoMark」,但社交源在
   LogoMark 里没有品牌条目,结果所有账号都退化成同一个 X 图标 —— 既不是品牌
   也不是头像。图床(v3.11)落地后代理链路已经现成,故改为用真实头像。 */
function SocialAvatar({ avatarUrl, source, fallbackName, className = '' }) {
  const [src, setSrc] = useState(() => (avatarUrl ? mediaProxyUrl(avatarUrl) : ''));
  const [failed, setFailed] = useState(false);
  const handleError = useCallback(() => {
    setSrc((current) => {
      if (avatarUrl && current !== avatarUrl) return avatarUrl; // 代理失败 → 原链直连
      setFailed(true);
      return current;
    });
  }, [avatarUrl]);

  if (avatarUrl && !failed) {
    return <img className={`social-avatar-img ${className}`} src={src} alt="" loading="lazy" decoding="async" onError={handleError} />;
  }
  if (source) {
    return <LogoMark company={resolveCompany(source)} size="s34" emoji={source.icon} className="social-avatar" />;
  }
  return <span className="social-initial" aria-hidden="true">{(fallbackName || '?').slice(0, 1).toUpperCase()}</span>;
}

/* 引用推:内缩嵌套卡。与转推的「顶部归属行」形态必须可区分,
   否则读者判断不了「这话是谁说的」。
   zhText(issue #349):给了就显示这段译文、不显示原文(与主推同一个语言开关);整卡是原推链接,
   卡内不放按钮,换语言归卡片底栏。swapped = 这张卡换过语言,换的那一下淡入。 */
function SocialQuote({ quoted, zhText = null, swapped = false }) {
  if (!quoted || (!quoted.text && !quoted.author_name)) return null;
  const quoteAvatar = quoted.author_avatar_url_large || quoted.author_avatar_url || '';
  const body = (
    <>
      <span className="social-quote-head">
        {quoteAvatar && (
          <img className="social-quote-avatar" src={mediaProxyUrl(quoteAvatar)} alt="" loading="lazy" decoding="async" />
        )}
        <span className="social-quote-name">{quoted.author_name || quoted.author_handle || '原推'}</span>
        {quoted.author_handle && <span className="social-quote-meta">@{quoted.author_handle}</span>}
      </span>
      {(zhText || quoted.text) && (
        <span key={zhText ? 'zh' : 'orig'} className={`social-quote-text${swapped ? ' is-swap' : ''}`}>
          {zhText || quoted.text}
        </span>
      )}
    </>
  );
  if (!quoted.url) return <div className="social-quote">{body}</div>;
  return (
    <a className="social-quote" href={quoted.url} target="_blank" rel="noreferrer noopener">
      {body}
    </a>
  );
}

// 推文卡骨架:头像块 + 名条 + 数行文本(形状贴近 .social-post,参照 Folo 加载态)
function SocialCardsSkeleton({ count = 3 }) {
  const widths = ['w-11/12', 'w-full', 'w-3/5'];
  return (
    <div aria-hidden="true">
      {Array.from({ length: count }).map((_, i) => (
        <div key={i} className="social-skel">
          <div className="skeleton social-skel-avatar" />
          <div className="social-skel-body">
            <div className="skeleton h-3 w-32" />
            {widths.map((w, j) => (
              <div key={j} className={`skeleton mt-2 h-3 ${w}`} />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

/* 推文翻译底栏(issue #84 的位置,issue #349 的语义):卡片最后一行——语言开关管整张卡片(主推 + 引用推),
   所以放在整张卡片末尾;「显示更多」仍紧贴正文,只管正文折叠。位置不随状态移动。
   view 见 utils/socialTranslate.socialCardView:显示中文时是「✦ 已译为中文 · 原文」,显示原文而有译文可看 /
   可向 AI 要时是「✦ 译为中文」;额度用尽只给说明,不给重试。 */
function SocialTranslateRow({ article, view, message = '', withQuote, onToggle }) {
  // 把这张卡自己的视图交给开关:开关不重新推导(同一条推文在别的列表里默认语言可能不同)
  const toggle = () => onToggle?.(article, view);
  let body;
  if (view.status === 'loading') {
    body = (
      <button type="button" className="social-tr-btn" disabled>
        <Loader2 className="animate-spin" aria-hidden="true" />
        翻译中…
      </button>
    );
  } else if (view.status === 'quota') {
    body = <span className="social-tr-note">{message || '今日 AI 翻译次数已用完，明天再试'}</span>;
  } else if (view.status === 'error') {
    body = (
      <span className="social-tr-err">
        <span className="social-tr-note">翻译失败</span>
        <button type="button" className="social-tr-retry" onClick={toggle}>重试</button>
      </span>
    );
  } else if (view.action === 'original') {
    body = (
      <span className="social-tr-mark">
        <Sparkles aria-hidden="true" />
        <span>已译为中文</span>
        <span className="social-tr-sep" aria-hidden="true">·</span>
        <button type="button" className="social-tr-hide" aria-label="显示原文" onClick={toggle}>原文</button>
      </span>
    );
  } else {
    body = (
      <button
        type="button"
        className="social-tr-btn"
        title={withQuote ? '将这条推文和引用推译为中文' : '将这条推文译为中文'}
        onClick={toggle}
      >
        <Sparkles aria-hidden="true" />
        译为中文
      </button>
    );
  }
  return <div className="social-tr-row" aria-live="polite">{body}</div>;
}

// 转推:顶层 author_* 是转推者,reposted.* 是原作者(后端契约);顶层 text 在转推时是 "RT @xxx: …" 截断形式,
// 故正文取 reposted.text。卡片与长按预览卡共用这一份取法。
function postAuthorOf(article, ext, source, sourceName) {
  const reposted = ext.reposted && typeof ext.reposted === 'object' ? ext.reposted : null;
  return {
    reposted,
    authorName: reposted?.author_name || ext.author_name || sourceName || article.source_id,
    authorHandle: reposted?.author_handle || ext.author_handle || '',
    // 头像:大图优先(X 默认 _normal 是 48px,后端已派生 _400x400);转推取原作者的
    avatarUrl: reposted
      ? (reposted.author_avatar_url_large || reposted.author_avatar_url || '')
      : (ext.author_avatar_url_large || ext.author_avatar_url || source?.avatar_url || ''),
    text: (reposted?.text || article.content || '').trim(),
  };
}

// 长按预览卡(issue #230 批 4a;样页拍板 5「长按写清对象 = 抬起预览卡」、拍板 22「长按扩到播客卡与社交卡」):
// 只读小卡——头像 · 作者 · @handle · 时间 / 正文前几行;没有动作钮与配图(动作就在下面的动作单里)。
// 正文的语言与下面那张卡一致(issue #349):translation 是这张卡的逐卡状态(读者在卡上切回过原文就显示原文),
// searchQuery 是那张卡所在列表的搜索词(搜的词只在原文里时卡片显示原文,预览卡跟着)
export function SocialPeek({ article, source = null, sourceName = '', translation = null, searchQuery = '' }) {
  const ext = parseExt(article);
  const { preferChinese } = useTitlePreference();
  const { reposted, authorName, authorHandle, avatarUrl, text: originalText } = postAuthorOf(article, ext, source, sourceName);
  const view = socialCardView({
    cached: socialCachedZh(article),
    entry: currentSocialTranslation(translation, socialSignatureOf(socialTranslationSources(article, ext))),
    preferChinese,
    searchQuery,
    original: socialOriginalTexts(article, ext),
  });
  const text = (view.showZh && view.zh.text) || originalText;
  const stamp = article.publish_date || article.fetched_date;
  // 末行渐隐只在三行确实装不下时出现(issue #346):一两行的短推文不能被淡掉
  const [textRef, cut] = useClampCut(Boolean(text), text);
  return (
    <div className="m-peek-card m-peek-social">
      <div className="social-body">
        <span className="social-avatar-wrap">
          <SocialAvatar avatarUrl={avatarUrl} source={reposted ? null : source} fallbackName={authorName} />
        </span>
        <div className="min-w-0">
          <div className="social-post-head">
            <span className="social-name">{authorName}</span>
            {authorHandle && <span className="social-handle">@{authorHandle}</span>}
            <span className="social-dot">·</span>
            <span className="social-handle">{formatRelativeTime(stamp, '')}</span>
          </div>
          {text && <p ref={textRef} className={`social-text m-peek-text${cut ? ' is-cut' : ''}`}>{text}</p>}
        </div>
      </div>
    </div>
  );
}

// memo:未读轮询/搜索键入等高频父级渲染下,仅 props 实际变化的卡片重渲
// (回调经 ReaderTab latest-ref 稳定包装,article 引用在增量追加下不变)。
const SocialPost = memo(function SocialPost({
  article,
  source,
  sourceName,
  unread,
  favorite,
  favPending,
  readPending,
  showPlatform,
  searchQuery = '',
  onToggleFavorite,
  onToggleRead,
  onContextMenu,
  // 手机壳的长按(issue #230 批 4a,审计 M-04):useLongPress 的 bind 工厂(稳定引用,memo 不失效)。
  // 给了就由它接管长按与 contextmenu(iOS 不派发 contextmenu,只能靠触摸计时),onContextMenu 不再单挂
  press = null,
  ctxAnchor = false,
  translateEnabled = false,
  translation = null,
  onToggleTranslation,
}) {
  const ext = useMemo(() => parseExt(article), [article]);
  const [expanded, setExpanded] = useState(false);
  const { preferChinese } = useTitlePreference();
  // 哪几段需要翻译由 X 的 lang 加中文启发式判定(issue #84)。逐卡状态按原文签名取——重新加载拿到新正文 /
  // 新引用时,旧译文不挂到新原文下(检视 R1-02)
  const trSources = useMemo(() => socialTranslationSources(article, ext), [article, ext]);
  const trSig = useMemo(() => socialSignatureOf(trSources), [trSources]);
  const tr = currentSocialTranslation(translation, trSig);

  // 转推者 / 原作者、头像与正文的取法见 postAuthorOf(长按预览卡共用)
  const { reposted, authorName, authorHandle, avatarUrl, text: originalText } = postAuthorOf(article, ext, source, sourceName);
  const quoted = ext.quoted && typeof ext.quoted === 'object' ? ext.quoted : null;
  const mediaUrls = reposted?.media_urls?.length ? reposted.media_urls : ext.media_urls;

  // 显示哪种语言(issue #349):译文原位替换原文。有译文就按「优先显示中文」偏好直接显示中文,读者在这张卡上
  // 切过就听这张卡的;没有译文显示原文,AI 可用时底栏给「译为中文」。判定在 utils/socialTranslate.socialCardView
  const view = useMemo(() => socialCardView({
    cached: socialCachedZh(article),
    entry: tr,
    preferChinese,
    aiEnabled: translateEnabled,
    translatable: Boolean(trSig),
    searchQuery,
    original: socialOriginalTexts(article, ext),
  }), [article, ext, tr, preferChinese, translateEnabled, trSig, searchQuery]);
  const text = (view.showZh && view.zh.text) || originalText;
  const quotedZh = view.showZh ? view.zh.quoted : null;
  // 换过语言之后,换的那一下淡入;首次渲染不动(渲染期派生状态,React 认可的写法)
  const [langSeen, setLangSeen] = useState(view.showZh);
  const [swapped, setSwapped] = useState(false);
  if (langSeen !== view.showZh) {
    setLangSeen(view.showZh);
    setSwapped(true);
  }

  // 折叠(issue #346):字数只决定进不进折叠态;「显示更多」看折叠态是否真的截掉了内容(量出来的 cut),
  // 排得下的长推文不出按钮。判定口径在 utils/socialClamp
  const candidate = socialClampCandidate(text);
  const clamped = candidate && !expanded;
  const [textRef, cut] = useClampCut(clamped, text);
  const stamp = article.publish_date || article.fetched_date;

  return (
    <article
      className={`social-post ${unread ? '' : 'is-read'} ${ctxAnchor ? 'is-ctx-anchor' : ''}${press ? ' m-press' : ''}`}
      onContextMenu={!press && onContextMenu ? (e) => onContextMenu(e, article, 'social') : undefined}
      {...(press ? press(article) : null)}
    >
      {/* 读态由整卡文字降 muted 表达(is-read),不另画未读点(issue #199);读屏补一句「未读」 */}
      {unread && <span className="sr-only">未读</span>}
      {reposted && (
        <p className="social-repost">
          <Repeat2 className="h-[13px] w-[13px]" aria-hidden="true" />
          {/* 转推者是帖子顶层的作者(issue #344):合集源里一个源有很多账号,源名不是转推者 */}
          {reposterLabel(ext, sourceName, article.source_id)} 转推
        </p>
      )}
      <div className="social-body">
        <span className="social-avatar-wrap">
          {/* 转推时头像跟着「原作者」走,与名字/handle 保持同一主体 */}
          <SocialAvatar
            avatarUrl={avatarUrl}
            source={reposted ? null : source}
            fallbackName={authorName}
          />
          {showPlatform && (
            <span className="social-plat" title={platformLabelOf(ext.platform || source?.platform)}>
              <PlatformGlyph platform={ext.platform || source?.platform} />
            </span>
          )}
        </span>

        <div className="min-w-0">
          <div className="social-post-head">
            <span className="social-name">{authorName}</span>
            {authorHandle && <span className="social-handle">@{authorHandle}</span>}
            <span className="social-dot">·</span>
            {/* 时间戳即原推链接 —— 社交媒体通用语汇,零学习成本 */}
            {article.source_url ? (
              <a
                className="social-time"
                href={article.source_url}
                target="_blank"
                rel="noreferrer noopener"
                title={`在原平台打开 · ${formatDateTime(stamp)}`}
              >
                {formatRelativeTime(stamp, '')}
              </a>
            ) : (
              <span className="social-handle" title={formatDateTime(stamp)}>{formatRelativeTime(stamp, '')}</span>
            )}
            <span className="social-head-sp" />
            <span className="social-acts">
              <button
                type="button"
                className={`social-act ${favorite ? 'is-fav' : ''}`}
                aria-label={favorite ? '取消收藏' : '收藏'}
                title={favorite ? '取消收藏' : '收藏'}
                disabled={favPending}
                onClick={() => onToggleFavorite?.(article)}
              >
                {favPending
                  ? <Loader2 className="h-[15px] w-[15px] animate-spin" />
                  : <Star className="h-[15px] w-[15px]" fill={favorite ? 'currentColor' : 'none'} />}
              </button>
              <button
                type="button"
                className="social-act"
                aria-label={unread ? '标为已读' : '标为未读'}
                title={unread ? '标为已读' : '标为未读'}
                disabled={readPending}
                onClick={() => onToggleRead?.(article, unread)}
              >
                {readPending
                  ? <Loader2 className="h-[15px] w-[15px] animate-spin" />
                  : unread
                    ? <Check className="h-[15px] w-[15px]" />
                    : <Circle className="h-[15px] w-[15px]" />}
              </button>
            </span>
          </div>

          {text && (
            <p
              key={view.showZh && view.zh.text ? 'zh' : 'orig'}
              ref={textRef}
              className={`social-text${clamped ? ' is-clamped' : ''}${clamped && cut ? ' is-cut' : ''}${swapped ? ' is-swap' : ''}`}
            >
              {searchQuery ? highlightMatch(text, searchQuery) : text}
            </p>
          )}
          {socialMoreVisible({ candidate, expanded, cut }) && (
            <button type="button" className="social-more" onClick={() => setExpanded((v) => !v)}>
              {expanded ? '收起' : '显示更多'}
            </button>
          )}

          <SocialMedia urls={mediaUrls} />
          <SocialQuote quoted={quoted} zhText={quotedZh} swapped={swapped} />
          {(view.status || view.action) && (
            <SocialTranslateRow
              article={article}
              view={view}
              message={tr?.message || ''}
              withQuote={'quoted' in trSources}
              onToggle={onToggleTranslation}
            />
          )}
        </div>
      </div>
    </article>
  );
});

export default function SocialFlow({
  articles = [],
  sourceMap = {},
  sourceNameMap = {},
  unreadCount = 0,
  unreadOnly = false,
  onUnreadOnlyChange,
  isArticleUnread,
  favoriteIds,
  favTogglingId,
  onToggleFavorite,
  favOnly = false,
  onToggleFavOnly,
  searchOpen = false,
  searchInput = '',
  searchQuery = '',
  onSearchInputChange,
  onToggleSearch,
  readTogglingId,
  onToggleRead,
  onPostContextMenu,
  // 手机壳:卡片长按的 bind 工厂(useLongPress;issue #230 批 4a,审计 M-04),给了就不再走 onPostContextMenu
  pressBind = null,
  ctxAnchorKey = null,
  onMarkAllRead,
  markingRead = false,
  loading = false,
  hasMore = false,
  loadingMore = false,
  onLoadMore,
  platformCount = 1,
  activeSourceId = null,
  emptyHint = '暂无动态',
  // 空态的第一个动作(issue #230 批 4a,审计 M-41;conventions §1):{ label, onClick },不给就只有一句话
  emptyAction = null,
  // 推文翻译:translateEnabled = AI 可用(没有译文的推文才需要它,有译文的照常换语言);
  // translations 是 useReaderState 的逐卡状态(issue #84 / #349)
  translateEnabled = false,
  translations = {},
  onToggleTranslation,
  // 移动壳(v3.29 Wave3):头部控件(seg/标读/搜索)由移动顶栏承担,本组件只出卡片流;
  // 自绘浮层滚动条一并关闭——它解决的是桌面 macOS gutter 占位,移动端原生即 overlay。
  headless = false,
  // 桌面整幅页面形态(issue #279 第二批):给了它(页边的账号列表)就按「页头随页面滚走 + 正文列与页边并排」渲染;手机壳不传
  side = null,
  // 手机壳列表顶一行(issue #230:只看未读 / 当前筛选),放在滚动区最上面;桌面不传
  topSlot = null,
}) {
  const showPlatform = platformCount > 1;
  const scopeName = activeSourceId ? (sourceNameMap[activeSourceId] || activeSourceId) : null;

  // 浮层滚动条(压在卡片上,内容满宽)
  const socialScrollRef = useRef(null);
  const socialThumbRef = useRef(null);
  const resyncSocialScrollbar = useOverlayScrollbar(socialScrollRef, socialThumbRef, !headless);
  useEffect(() => { resyncSocialScrollbar(); }, [articles, loading, resyncSocialScrollbar]);

  // 无限滚动:哨兵进入视口(提前 500px)即自动追加,取代「加载更多」按钮
  const sentinelRef = useRef(null);
  useEffect(() => {
    const el = sentinelRef.current;
    if (!el || !hasMore) return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && hasMore && !loadingMore && !loading) onLoadMore?.();
      },
      { rootMargin: '500px' },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasMore, loadingMore, loading, onLoadMore]);

  // 页头与正文列提成常量:手机壳与桌面旧形态下页头在滚动区外;桌面整幅页面(side = 页边的账号列表,issue #279 第二批)里
  // 页头随页面滚走,正文列与页边并排。两种形态渲染同一份标记。
  const headEl = headless ? null : (
      <header className="reader-social-head">
        {/* 标题常显(搜索靠右展开、已不与标题冲突,故不再隐藏);副标「N 个账号 · M 未读」
            已撤(减噪);收藏筛选时标题仅「收藏」二字。 */}
        <span className="reader-social-title">{favOnly ? '收藏' : scopeName || '社交媒体'}</span>
        {/* 全部/未读 seg → 全部标读 →(搜索展开时)搜索框 → 搜索开关。收藏过滤入口已移至源栏;
            收藏过滤/搜索展开时未读语义关闭,seg 与标读钮让位隐藏。 */}
        <div className="reader-social-actions">
          {!favOnly && !searchOpen && (
            <>
              <div className="reader-seg" role="group" aria-label="未读过滤">
                <button
                  type="button"
                  className={`reader-seg-btn ${unreadOnly ? '' : 'is-on'}`}
                  aria-pressed={!unreadOnly}
                  onClick={() => onUnreadOnlyChange?.(false)}
                >
                  全部
                </button>
                <button
                  type="button"
                  className={`reader-seg-btn ${unreadOnly ? 'is-on' : ''}`}
                  aria-pressed={unreadOnly}
                  onClick={() => onUnreadOnlyChange?.(true)}
                >
                  未读
                </button>
              </div>
              <button
                type="button"
                className="reader-unread-icon"
                aria-label={activeSourceId ? '本来源全部标为已读' : '本容器全部标为已读'}
                title={activeSourceId ? '本来源全部标为已读' : '本容器全部标为已读'}
                disabled={markingRead || unreadCount === 0}
                onClick={() => onMarkAllRead?.()}
              >
                {markingRead
                  ? <Loader2 className="h-4 w-4 animate-spin" />
                  : <CheckCheck className="h-4 w-4" />}
              </button>
            </>
          )}
          {/* 收藏星(issue #27 五稿):与文章列头同一枚;收藏过滤开着时也要能点回来,故不进上面的守卫 */}
          {!searchOpen && onToggleFavOnly && (
            <button
              type="button"
              className={`reader-unread-icon reader-fav-toggle ${favOnly ? 'is-on' : ''}`}
              aria-pressed={favOnly}
              aria-label={favOnly ? '取消只看收藏' : '只看收藏'}
              title={favOnly ? '取消只看收藏' : '只看收藏'}
              onClick={() => onToggleFavOnly()}
            >
              <Star className="h-4 w-4" fill={favOnly ? 'currentColor' : 'none'} />
            </button>
          )}
          {searchOpen && (
            <div className="reader-search-inline reader-social-search">
              <Search className="h-4 w-4 shrink-0 text-slate-500" />
              <input
                type="text"
                value={searchInput}
                onChange={(e) => onSearchInputChange?.(e.target.value)}
                placeholder="搜索我的阅读…"
                className="reader-search-input"
                autoFocus
              />
            </div>
          )}
          <button
            type="button"
            aria-pressed={searchOpen}
            aria-label={searchOpen ? '关闭搜索' : '搜索'}
            title={searchOpen ? '关闭搜索' : '搜索'}
            className={`reader-search-icon ${searchOpen ? 'is-on' : ''}`}
            onClick={() => onToggleSearch?.()}
          >
            {searchOpen ? <X className="h-4 w-4" /> : <Search className="h-4 w-4" />}
          </button>
        </div>
      </header>
  );
  const colEl = (
        <div className="reader-social-col">
          {loading ? (
            <SocialCardsSkeleton count={3} />
          ) : articles.length === 0 ? (
            <div className="reader-empty reader-empty-tall">
              {favOnly ? <Star className="h-6 w-6 text-slate-300" /> : <AtSign className="h-6 w-6 text-slate-300" />}
              <span>
                {favOnly
                  ? '这里还没有收藏，卡片右上角点星标即可收藏'
                  : unreadOnly ? '没有未读动态，都看完啦' : emptyHint}
              </span>
              {emptyAction && (
                <button type="button" className="action-button action-button-secondary reader-empty-act" onClick={emptyAction.onClick}>
                  {emptyAction.label}
                </button>
              )}
            </div>
          ) : (
            <>
              {articles.map((article, index) => {
                const key = dayKeyOf(article);
                const showLabel = index === 0 || key !== dayKeyOf(articles[index - 1]);
                return (
                  <Fragment key={article.id}>
                    {showLabel && <div className="reader-social-day">{dayLabelOf(key)}</div>}
                    <SocialPost
                      article={article}
                      source={sourceMap[article.source_id]}
                      sourceName={sourceNameMap[article.source_id]}
                      unread={isArticleUnread ? isArticleUnread(article) : false}
                      favorite={favoriteIds?.has(article.id)}
                      favPending={favTogglingId === article.id}
                      readPending={readTogglingId === article.id}
                      showPlatform={showPlatform}
                      searchQuery={searchQuery}
                      onToggleFavorite={onToggleFavorite}
                      onToggleRead={onToggleRead}
                      onContextMenu={onPostContextMenu}
                      press={pressBind}
                      ctxAnchor={ctxAnchorKey === `social:${article.id}`}
                      translateEnabled={translateEnabled}
                      translation={translations[article.id] || null}
                      onToggleTranslation={onToggleTranslation}
                    />
                  </Fragment>
                );
              })}
              {/* 无限滚动哨兵 + 骨架占位(不再有「加载更多」按钮) */}
              {hasMore && (
                <div ref={sentinelRef} className="reader-load-sentinel" aria-hidden="true">
                  {loadingMore && <SocialCardsSkeleton count={2} />}
                </div>
              )}
              {!hasMore && articles.length > 0 && (
                <p className="reader-social-end">已到底部</p>
              )}
            </>
          )}
        </div>
  );

  return (
    <section className={`reader-col reader-social ${side ? 'is-page' : ''}`.trim()} aria-label="社交媒体">
      {!side && headEl}

      <div className="reader-scrollwrap">
      <div className="reader-social-scroll" ref={socialScrollRef}>
        {topSlot}
        {side ? (
          <div className="reader-page-wrap">
            {headEl}
            <div className="reader-social-split">
              {colEl}
              <aside className="reader-social-side" aria-label="订阅的账号">{side}</aside>
            </div>
          </div>
        ) : colEl}
      </div>
      <div ref={socialThumbRef} className="ovl-thumb" aria-hidden="true" />
      </div>
    </section>
  );
}
