import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useReaderState } from '../hooks/useReaderState';
import { compactLayoutMatches } from '../hooks/useCompactLayout';
import PlayerProvider from './player/PlayerProvider';
import { loadReaderMarkdownView } from '../utils/readerMarkdownLoader';
import { createDualLazyLoader } from '../utils/readerTrimHelpers';
import { DEFAULT_EVENT_RANGE, DEFAULT_RANKING_SEGMENT } from '../utils/rankings';
import { holdIntent, releaseIntent } from '../utils/readerMotion';

// 桌面四栏(ReaderTab)与移动壳(MobileReader)按当前视口形态按需加载(issue #358 Wave P1):
// 桌面会话不下载 ./mobile/* 视图树,手机会话不下载 ~2000 行桌面四栏与桌面动效层;
// 首载失败由 consumeError 转同步抛错交外层 TabErrorBoundary 显示重试入口(防 React Suspense 无限重挂);
// 跨 1024px 断点翻转时先在后台拉齐对侧壳、保留已挂载壳与 PlayerProvider(拉取失败也不拆毁正在播放的外壳),就绪后同帧原子切换。
const defaultShellLoader = createDualLazyLoader({
  desktop: () => import('./ReaderTab'),
  mobile: () => import('./mobile/MobileReader'),
});

// 数据、当前位置与外出返回路径(早报 / 榜单)只保留一份。宽度变化只替换视图，不重新加载阅读器。
// 全局播放器(issue #199)也挂在这一层:桌面 ⇄ 手机互切、换文章 / 容器 / 页面都不卸载,播放不中断。
// 播放条本身由两个视图各自挂在自己的外壳里(.reader-shell / .m-shell):手机外壳是 fixed 的层叠上下文,
// 条要排在正文页(40)之上、抽屉 / 动作单(50 / 60)之下,只能与它们同在一个上下文里。
function ReaderWorkspaceBody({ mobile, targetMobile, View, surfaceActive = true, ...props }) {
  const { personalDigestEnabled, initialArticleId, showToast, account, onDeepLinkConsumed } = props;
  const initialPage = personalDigestEnabled && !initialArticleId ? 'brief' : null;
  const [page, setPageState] = useState(initialPage);
  const pageRef = useRef(initialPage);
  const setPage = useCallback((next) => {
    setPageState((current) => {
      const resolved = typeof next === 'function' ? next(current) : next;
      pageRef.current = resolved;
      return resolved;
    });
  }, []);
  // 外出返回带:从早报或榜单点进站内原文的这一程(ctx.from === 'rankings' 是榜单,否则是早报),阅读窗顶「返回」/ 手机正文页返回用它;
  // 返回时把它交给对应页面的 restore(早报落回同一版同一卷动位置;榜单回到那件事 / 那一段与原位置)
  const [briefReturn, setBriefReturn] = useState(null);
  const [briefRestore, setBriefRestore] = useState(null);
  const [rankingRestore, setRankingRestore] = useState(null);
  const [discoverTab, setDiscoverTab] = useState('sources');
  const [interestVersion, setInterestVersion] = useState(0);
  // 榜单(issue #221):当前段与热点事件的时间范围放在这一层——关掉再打开回到上次的段,桌面 ⇄ 手机互切不丢;
  // 默认热点事件 · 本周,不随当前视图(文章 / 播客)选段
  const [rankingSegment, setRankingSegment] = useState(DEFAULT_RANKING_SEGMENT);
  const [rankingRange, setRankingRange] = useState(DEFAULT_EVENT_RANGE);

  // 识别「真正发生壳替换」与「对侧壳异步下载期间的重排静默帧」(Codex P2-4 & 复检 P2-4):
  // - briefPlace 引用保持整个工作区生命周期恒定(useMemo 空依赖 + latest-ref),避免 targetMobile 翻转触发早报 useLayoutEffect 提前 cleanup;
  // - 早报页只在 page === 'brief' 时挂载:对侧壳下载期间读者若自己切去榜单/列表,pageRef 已变为非 'brief',卸载时不误记跨壳交接;
  // - 视口刚跨过断点那一帧浏览器先按新宽度重排夹紧 scrollTop,由 settledTargetRef 挡掉这一帧合成 scroll;
  //   下一帧起若对侧壳仍在下载而读者继续滚动旧壳,照常记录最新阅读位置。
  const settledTargetRef = useRef(targetMobile);
  const layoutStateRef = useRef({ mobile, targetMobile });
  useEffect(() => {
    layoutStateRef.current = { mobile, targetMobile };
  }, [mobile, targetMobile]);
  useEffect(() => {
    if (settledTargetRef.current === targetMobile) return undefined;
    const frame = window.requestAnimationFrame(() => {
      settledTargetRef.current = targetMobile;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [targetMobile]);

  const canRecordScroll = useCallback(() => {
    const liveCompact = compactLayoutMatches();
    const { mobile: curMobile, targetMobile: curTarget } = layoutStateRef.current;
    if (curMobile === liveCompact) return true;
    return curTarget === liveCompact && settledTargetRef.current === liveCompact;
  }, []);

  // 早报正在看的那一期与读到的位置(审计 M-36,issue #230 批 4a):跨 1024 换版式时早报页随视图卸载重挂,
  // 旧的那份卸载前把 {date, revision, progress} 交到这里,新的那份挂载时取走接着看(iPad 旋转不再跳回今天、回到顶)
  const briefPlaceRef = useRef(null);
  const briefPlace = useMemo(() => ({
    isSwapping: (briefMobile) => pageRef.current === 'brief' && compactLayoutMatches() !== briefMobile,
    canRecordScroll: () => canRecordScroll(),
    keep: (place) => { briefPlaceRef.current = place; },
    take: () => {
      const place = briefPlaceRef.current;
      briefPlaceRef.current = null;
      return place;
    },
  }), [canRecordScroll]);
  const closePage = useCallback(() => setPage(null), [setPage]);
  const setBriefOpen = useCallback((open) => setPage(open ? 'brief' : null), [setPage]);
  const setRankingsOpen = useCallback((open) => setPage(open ? 'rankings' : null), [setPage]);
  useEffect(() => {
    if (!personalDigestEnabled) setPage((current) => current === 'brief' ? null : current);
  }, [personalDigestEnabled, setPage]);
  // 带深链直达某篇正文时立即并行拉取 Markdown 渲染器;常规首屏(早报 / 列表 / 社交)不再挂载 +5s 无条件预取(issue #358 Wave P1)
  useEffect(() => {
    if (initialArticleId) loadReaderMarkdownView().catch(() => {});
  }, [initialArticleId]);

  const rs = useReaderState({
    showToast,
    account,
    initialArticleId,
    onDeepLinkConsumed,
    onBeforeOpenArticle: closePage,
    interestAxisEnabled: personalDigestEnabled,
    aiEnabled: props.aiEnabled,
    // 手机壳的内容 Tab 只放订阅聚合;来源 / 收藏 / 兴趣在订阅 Tab 的推入页(issue #230 批 3a)
    aggregateOnly: mobile,
  });
  const tab = page || rs.mode;
  // 点播放条的标题 / 封面 = 打开正在播的那一期(切到所在容器,关掉早报 / 榜单 / 发现;手机即入栈正文页)
  const { openArticleById } = rs;
  const openPlayingItem = useCallback((item) => {
    if (!item?.articleId) return;
    setBriefReturn(null);
    // 动效(issue #301):请求回来才换内容,入口处挂起触发方式;失败或被盖过就放下(换上之后由 ReaderTab 放)
    const intent = holdIntent();
    Promise.resolve(openArticleById(item.articleId)).then((opened) => { if (!opened) releaseIntent(intent); });
  }, [openArticleById]);
  const setTab = useCallback((next) => {
    setPage((current) => {
      const value = typeof next === 'function' ? next(current || rs.mode) : next;
      // 手机壳的四个 Tab(issue #230):早报 / 订阅 / 榜单是页,内容 = 当前容器(rs.mode);其它值一律回内容
      return value === 'brief' || value === 'rankings' || value === 'subs' ? value : null;
    });
  }, [rs.mode, setPage]);
  // 工作区根:滚动位置恢复的查询范围,也是播放条写「让位 / 浮钮避让」变量的宿主
  const rootRef = useRef(null);
  const view = {
    briefOpen: page === 'brief', setBriefOpen,
    rankingsOpen: page === 'rankings', setRankingsOpen,
    rankingSegment, setRankingSegment, rankingRange, setRankingRange,
    rankingRestore, setRankingRestore,
    briefReturn, setBriefReturn, briefRestore, setBriefRestore, briefPlace,
    discoverTab, setDiscoverTab, interestVersion, setInterestVersion,
    tab, setTab, playerHostRef: rootRef, openPlayingItem,
  };
  // 只记录两个可见阅读区域的滚动位置，不复制列表/正文，也不写 storage。
  // 跨版式正文高度会变化，用阅读进度恢复；列表保留偏移，普通切篇/筛选仍由原逻辑归零。
  const scrollRef = useRef({});
  const previousLayout = useRef(mobile);
  const articleKey = rs.activeArticle?.id;
  const listKey = JSON.stringify([rs.mode, rs.activeSourceId, rs.activeTagId, rs.activeCustomInterestId, rs.interestRevision, rs.sessionKey, rs.listWindowRevision, rs.scope, rs.searchQuery, rs.unreadOnly, rs.kindFilter, rs.podcastGuideFilter]);
  const captureScroll = (event) => {
    const el = event.target;
    // 手机订阅 Tab 的推入页是另一个列表实例(issue #230 批 3a):它的滚动不是主列表的位置
    if (el.closest?.('[data-own-list]')) return;
    const kind = el.matches('.reader-pane, .m-read-scroll') ? 'article'
      : el.matches('.reader-list-scroll, .m-list, .reader-social-scroll') ? 'list' : null;
    if (!kind) return;
    // 浏览器可能先按新宽度重排旧视图、派发 scroll，再通知媒体查询切换。
    // 这不是用户阅读进度；不能覆盖仍待恢复的旧版式快照(等待对侧壳下载落定后的真实用户滚动允许记录)。
    if (!canRecordScroll()) return;
    scrollRef.current[kind] = {
      key: kind === 'article' ? articleKey : listKey,
      top: el.scrollTop,
      progress: el.scrollTop / Math.max(1, el.scrollHeight - el.clientHeight),
    };
  };
  useEffect(() => {
    if (previousLayout.current === mobile) return;
    previousLayout.current = mobile;
    for (const [kind, selector, key] of [
      ['article', '.reader-pane, .m-read-scroll', articleKey],
      ['list', '.reader-list-scroll, .m-list, .reader-social-scroll', listKey],
    ]) {
      const saved = scrollRef.current[kind];
      const el = rootRef.current?.querySelector(selector);
      if (el && saved?.key === key) {
        el.scrollTop = kind === 'article' ? saved.progress * (el.scrollHeight - el.clientHeight) : saved.top;
      }
    }
  }, [mobile, articleKey, listKey]);

  // 换版式时的主列表交接(codex 检视第 1 轮 P1-2 / P2-3),在绘制前做,不闪一帧错的版式:
  //  进桌面——手机推入页里读的那篇形态可能 ≠ 主列表容器,桌面阅读窗按容器画版式(播客 / 文章,社交容器不开阅读窗),
  //    主列表切到它的容器并保留右栏;
  //  进手机——内容 Tab 只放订阅聚合、没有来源筛选提示:没开正文时桌面留下的来源 / 兴趣下钻当场撤掉
  //    (开着正文的由 MobileReader.closeArticle 离开正文时撤,同一条规则)。只改会话状态,不写持久存储。
  const handoffLayoutRef = useRef(mobile);
  useLayoutEffect(() => {
    if (handoffLayoutRef.current === mobile) return;
    handoffLayoutRef.current = mobile;
    if (!mobile) {
      if (rs.activeArticle) rs.alignModeToArticle(rs.activeArticle, { keepArticle: true });
    } else if (!rs.activeArticle && (rs.activeSourceId || rs.activeTagId || rs.activeCustomInterestId)) {
      rs.dropNarrowing();
    }
  }, [mobile, rs]);

  return (
    <PlayerProvider username={account?.username || ''} active={surfaceActive}>
      <div ref={rootRef} className={`reader-ws ${mobile ? 'is-mobile' : 'is-desktop'}`} onScrollCapture={captureScroll}>
        <View {...props} rs={rs} view={view} />
      </div>
    </PlayerProvider>
  );
}

export default function ReaderWorkspace({ mobile: targetMobile, ...props }) {
  const targetKey = targetMobile ? 'mobile' : 'desktop';
  const [readyKey, setReadyKey] = useState(() => (defaultShellLoader.cache[targetKey] ? targetKey : null));
  const effectiveKey = defaultShellLoader.cache[targetKey] ? targetKey : readyKey;

  useEffect(() => {
    if (defaultShellLoader.cache[targetKey]) {
      if (readyKey !== targetKey) setReadyKey(targetKey);
      return undefined;
    }
    let alive = true;
    const attempt = () => {
      defaultShellLoader.load(targetMobile).then(
        () => { if (alive) setReadyKey(targetKey); },
        () => {
          // 已有可用阅读壳时对侧分包加载失败不拆毁当前壳与播放器(Codex P1-1);清掉失败记录以便网络恢复(online)或下次跨断点重试。
          defaultShellLoader.clearFailure(targetKey);
        },
      );
    };
    attempt();
    window.addEventListener('online', attempt);
    return () => {
      alive = false;
      window.removeEventListener('online', attempt);
    };
  }, [targetKey, targetMobile, readyKey]);

  if (!effectiveKey) {
    const initialErr = defaultShellLoader.readError(targetKey);
    if (initialErr) throw initialErr;
    throw defaultShellLoader.load(targetMobile);
  }
  const View = defaultShellLoader.cache[effectiveKey];
  return (
    <ReaderWorkspaceBody
      {...props}
      mobile={effectiveKey === 'mobile'}
      targetMobile={Boolean(targetMobile)}
      View={View}
    />
  );
}
