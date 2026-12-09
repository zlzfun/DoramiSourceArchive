import { authGeneration } from '../api';
import { blockedInterestQuery, canFilterCustomInterests, resolveInterestNavigation as resolveNavigation } from '../utils/readerInterestQuery';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useArticleTranslation } from './useArticleTranslation';
import { looksChinese } from '../utils/readerText';
import {
  Check,
  CheckCheck,
  ExternalLink,
  Eye,
  EyeOff,
  Link,
  Sparkles,
  Star,
  StarOff,
  Trash2,
  Undo2,
} from 'lucide-react';
import { copyText } from '../utils/clipboard';
import {
  currentSocialTranslation,
  socialCachedZh,
  socialCardView,
  socialOriginalTexts,
  socialToggledEntry,
  nextSocialQuotaExpiry,
  purgeExpiredSocialQuota,
  socialQuotaUntil,
  socialTranslationSignature,
} from '../utils/socialTranslate';
import { articleDeepLink } from '../utils/shareLink';
import { requestLogin } from '../utils/loginPrompt';
import { stripDuplicateLeadingHeading } from '../utils/markdownTitle';
import { titleZhFromResult } from '../utils/titleDisplay';
import { createBulkSubscribeDeadline, waitForBulkSubscribeSettlement } from '../utils/bulkSubscribe';
import { readerShapeOf } from '../utils/readerShape';
import { withFreshAnalysis } from '../utils/analysisProjection';
import {
  EMPTY_KIND_CHOICE,
  kindFilterFor,
  reconcileKindChoice,
} from '../utils/contentKind';
import {
  analysisTagSearch,
  preferredAnalysisSummary,
} from '../utils/analysis';
import { createListRegistry, markReadMatcher } from '../utils/articleList';
import { SOURCE_ROLES, sourceRoleOf } from '../sourceTaxonomy';
import { usePolling } from './usePolling';
import { useDebouncedValue } from './useDebouncedValue';
import { useTitlePreference } from './useTitlePreference';
import { useListLoader, useListWindow } from './useArticleList';
import { loadReaderMarkdownView, prefetchReaderMarkdownSpeculative } from '../utils/readerMarkdownLoader';
import {
  fetchReaderSources,
  fetchReaderCollections,
  subscribeCollection,
  unsubscribeCollection,
  fetchArticle,
  subscribeSource,
  subscribeSourcesByShape,
  fetchSourceBatchSubscriptionStatus,
  unsubscribeSource,
  fetchFavorites,
  fetchInterests,
  addFavorite,
  removeFavorite,
  translateSocialPost,
  recordArticleRead,
  fetchUnreadCounts,
  markAllRead,
  markScopeRead,
  markArticleRead,
  markArticleUnread,
  summarizeArticle,
  setSourceVisibility,
  createCustomSource,
  removeCustomSource,
} from '../api';

// ── 左栏一根轴(issue #27 五稿,样页 docs/design/dorami-interest-axis-quiet.html):
//    栏头二选一 axis = 'subscribed'(其下列已订阅源)| 'interest'(其下列关注的标签),互斥;
//    点一行 = 收窄到一项(activeSourceId / activeTagId),点栏头段 = 该轴全集。
//    favorite = 列头星:逐篇状态,与轴正交,可与任一轴取值组合。轴 + 收藏 按用户按容器记住。 ──
const SCOPE_STORAGE_PREFIX = 'dorami-reader-scope';
const DEFAULT_SCOPE = Object.freeze({ axis: 'subscribed', favorite: false });
export function readStoredScope(username, mode) {
  try {
    const raw = window.localStorage.getItem(`${SCOPE_STORAGE_PREFIX}:${username || 'anon'}:${mode}`);
    if (!raw) return { ...DEFAULT_SCOPE };
    const parsed = JSON.parse(raw);
    // 四稿存的是三布尔 {subscribed, interest, favorite}:兴趣单开 → 兴趣轴,其余 → 订阅轴
    const axis = parsed.axis === 'interest' || (parsed.axis === undefined && parsed.interest && parsed.subscribed === false)
      ? 'interest' : 'subscribed';
    return { axis, favorite: Boolean(parsed.favorite) };
  } catch {
    return { ...DEFAULT_SCOPE };
  }
}
function writeStoredScope(username, mode, scope) {
  try {
    window.localStorage.setItem(`${SCOPE_STORAGE_PREFIX}:${username || 'anon'}:${mode}`, JSON.stringify(scope));
  } catch { /* 隐私模式等写不进去:面板退化为会话态 */ }
}
// 列表请求参数的拼装(buildListFilters)与列表实例本身在 utils/articleList.js / hooks/useArticleList.js(issue #230 批 3a 拆出)
const UNREAD_POLL_MS = 60000; // 未读轻轮询间隔（标签页可见时才真正请求）

/**
 * 阅读器数据层 hook(移动波 Wave1 抽取,原逻辑整段来自 ReaderTab.jsx)。
 *
 * 职责边界:数据与动作——源目录/订阅、未读体系、收藏、列表加载(容器模型/搜索/
 * 无限滚动)、正文与 AI 缓存、深链落地、上下文菜单 items 构建。**视图胶水不在此**:
 * overlay 滚动条、memo 行的 latest-ref 稳定回调、右键弹层定位(useContextMenu)、
 * 品牌图回退等仍留在各视图组件——桌面(ReaderTab 四带式)与移动壳(页面栈)
 * 消费同一份本 hook,只各写自己的 JSX 与交互原语(hover/右键 vs 常显/长按)。
 *
 * listRef/sentinelRef 由本 hook 持有并返回:listRef 是切作用域时 scrollTop 归零的
 * 滚动容器,sentinelRef 是无限滚动哨兵(IO 未传 root,视口即根,两种布局通用);
 * 视图不挂它们也不会坏——归零与哨兵观察都对 null 容忍。
 */
export function useReaderState({
  showToast,
  account = null,
  // 读者 AI 可用(全局总闸 ∧ 账户开关 ∧ 模型已配置):文章后台翻译(#208)与推文翻译菜单项(#84)随它出没
  aiEnabled = false,
  // ── 站内分享深链(#/reader/a/{id}):带 id 进来时直接开这篇,消费后回调清空 ──
  initialArticleId = '',
  onDeepLinkConsumed,
  onBeforeOpenArticle,
  // 兴趣轴随「个人早报」能力位:关闭时兴趣端点 403、发现页也没有兴趣编辑面,轴切换整体不出、
  // 记住的兴趣轴回落到订阅轴(codex 检视 P2)
  interestAxisEnabled = true,
  // 手机壳(issue #230 批 3a):内容 Tab 只放订阅聚合 + 只看未读 / 类型 / 搜索;来源、收藏、兴趣的收窄都在
  // 订阅 Tab 的推入页(独立列表实例)。记住的兴趣轴 / 收藏星(桌面列头、旧版手机「我的 → 收藏」写的)
  // 在手机壳里就地回落成订阅全集,不改写存储——回到桌面照旧。
  aggregateOnly = false,
}) {
  const [sources, setSources] = useState([]);
  const [subscribedIds, setSubscribedIds] = useState(() => new Set());
  const [sourcesLoading, setSourcesLoading] = useState(true);
  const [sourcesLoadState, setSourcesLoadState] = useState(null);
  const sourcesRequestRef = useRef({ seq: 0 });
  const [activeSourceId, setActiveSourceId] = useState(null); // null = 当前容器的聚合流
  // ── 左栏一根轴(issue #27 五稿):scope = { axis, favorite };下钻项是 activeSourceId / activeTagId。
  //    点源 / 按 id 打开一篇 = 临时进入来源轴(不落盘);回聚合(goContainerAll / goView)读回记住的。 ──
  const scopeUser = account?.username || '';
  // 游客(issue #213):需要账号的写操作在这里统一拦下,弹登录提示而不发请求——
  // 桌面、移动壳、早报、发现页的调用点都经过这些处理函数,一处守住。
  const isGuest = account?.role === 'guest';
  const sessionKey = `${scopeUser}:${authGeneration()}`;
  const [storedScope, setScopeState] = useState(() => readStoredScope(scopeUser, 'article'));
  // 能力位关闭时兴趣轴不可达:记住的兴趣轴就地回落到订阅轴(不改写存储,重新开启即恢复);
  // 手机壳(aggregateOnly)同理回落到订阅全集。已是订阅全集时原样返回(身份不变,跨版式不重拉列表)
  const scope = useMemo(() => {
    if (aggregateOnly && (storedScope.axis !== 'subscribed' || storedScope.favorite)) return { ...DEFAULT_SCOPE };
    return interestAxisEnabled || storedScope.axis !== 'interest' ? storedScope : { ...storedScope, axis: 'subscribed' };
  }, [storedScope, interestAxisEnabled, aggregateOnly]);
  const scopeUserRef = useRef(scopeUser);
  useEffect(() => { scopeUserRef.current = scopeUser; }, [scopeUser]);
  // favOnly 沿用旧名给消费方(SocialFlow 等):列头收藏星开着
  const favOnly = scope.favorite;
  // 兴趣轴的下钻项(关注标签 id);与 activeSourceId 互斥(切轴即清)
  const [activeTagId, setActiveTagId] = useState(null);
  const [activeCustomInterestId, setActiveCustomInterestId] = useState(null);
  const [customInterests, setCustomInterests] = useState([]);
  const [interestsLoadState, setInterestsLoadState] = useState(null);
  const discoveryDecisionRef = useRef(null);
  const [interestCapabilities, setInterestCapabilities] = useState(null);
  const [interestUnion, setInterestUnion] = useState(false);
  const [interestRevision, setInterestRevision] = useState(null);
  const interestsRequestRef = useRef({ seq: 0, controller: null });
  // 关注的标签 = 兴趣轴的列表(v3.56 起兴趣只有关注一极);
  // 兴趣页保存后由 refreshInterests 刷新
  const [followedTags, setFollowedTags] = useState([]);
  const refreshInterests = useCallback(async () => {
    const ownerKey = sessionKey;
    const state = interestsRequestRef.current;
    if (state.ownerKey !== ownerKey) { setFollowedTags([]); setCustomInterests([]); }
    state.ownerKey = ownerKey;
    setInterestsLoadState({ ownerKey, status: 'loading' });
    state.controller?.abort();
    const seq = ++state.seq;
    if (!interestAxisEnabled || isGuest) {
      setFollowedTags([]); setCustomInterests([]); setInterestCapabilities(null); setInterestRevision(null);
      setInterestsLoadState({ ownerKey, status: 'disabled' });
      return;
    }
    const controller = new AbortController();
    state.controller = controller;
    try {
      const data = await fetchInterests({ signal: controller.signal });
      if (seq !== state.seq || state.ownerKey !== ownerKey || controller.signal.aborted) return;
      setFollowedTags((data.items || []).filter((it) => it.tag?.id)
        .map((it) => ({ id: it.tag.id, code: it.tag.code, kind: it.tag.kind, name: it.tag.name_zh || it.tag.name_en || String(it.tag.id) })));
      setCustomInterests(Array.isArray(data.custom_items) ? data.custom_items : []);
      setInterestCapabilities(data.capabilities || null);
      if (canFilterCustomInterests(data.capabilities)) setInterestUnion(true);
      setInterestRevision(data.revision ?? null);
      setInterestsLoadState({ ownerKey, status: 'ready' });
    } catch (error) {
      if (error.name !== 'AbortError' && seq === state.seq && state.ownerKey === ownerKey) {
        setInterestCapabilities(null); setCustomInterests([]);
        setInterestsLoadState({ ownerKey, status: 'error' });
      }
    }
  }, [interestAxisEnabled, isGuest, sessionKey]);
  useEffect(() => {
    refreshInterests();
    const state = interestsRequestRef.current;
    return () => { state.seq += 1; state.controller?.abort(); };
  }, [refreshInterests]);
  const hasInterests = followedTags.length > 0 || customInterests.some((item) => item.status === 'active');
  const resolveInterestNavigation = (ref) => resolveNavigation(ref, { tags: followedTags, custom: customInterests, capabilities: interestCapabilities });
  const activeCustomInterest = customInterests.find((item) => String(item.id) === activeCustomInterestId);
  const customInterestUnavailable = Boolean(activeCustomInterestId)
    && (!canFilterCustomInterests(interestCapabilities) || activeCustomInterest?.status !== 'active');
  // 兴趣轴分组(与源栏的角色分组同一形制:组头 + 行),按目录面分组,词汇与兴趣页一致
  const interestGroups = useMemo(() => {
    const meta = [['topic', '主题'], ['industry', '行业'], ['entity', '实体']];
    return meta
      .map(([key, label]) => ({ key, label, list: followedTags.filter((t) => t.kind === key) }))
      .filter((g) => g.list.length > 0);
  }, [followedTags]);
  const tagNameMap = useMemo(() => Object.fromEntries(followedTags.map((t) => [t.id, t.name])), [followedTags]);
  // 下钻的标签被取消关注(兴趣页里移出)→ 退回兴趣全集
  useEffect(() => {
    if (activeTagId && followedTags.length && !tagNameMap[activeTagId]) setActiveTagId(null);
  }, [activeTagId, followedTags.length, tagNameMap]);
  const [favoriteIds, setFavoriteIds] = useState(() => new Set());
  const [favTogglingId, setFavTogglingId] = useState(null);
  // 发现页(整页视图,取代源栏内联「发现更多来源」):true 时 条目列+阅读窗 被发现页取代
  const [discover, setDiscover] = useState(false);
  // 发现页初始形态(issue #55):从哪个容器进入就落在哪个形态——入口的上下文不在跳转那一刻丢掉。
  // 是**初值**不是锁定,页内形态 seg 仍可切;'all' 留给非容器入口(零订阅自动进入 / 早报页「管理订阅」/
  // 移动「我的」/ 首登兴趣引导)。mode 经 ref 读取,让 openDiscover 保持稳定引用——它是零订阅自动进入
  // effect 的依赖,若随 mode 变化,零订阅者从发现页预览某源(goSource 切容器)会被立刻弹回发现页。
  const [discoverShape, setDiscoverShape] = useState('all');
  const modeRef = useRef('article');   // 与下方 mode 同步(effect 在 mode 声明处)
  // 在途「按 id 打开」的序号(见 openArticleById):直接选文章 / 切视图 / 切源 / 进发现页
  // 都推进它,让慢网下尚未返回的早报卡打开作废,不再后到覆盖读者的直接导航(codex 检视 P2)
  const openSeqRef = useRef(0);
  // (useCallback 而非裸箭头:React Compiler 把渲染作用域裸函数里的 ref 写视作渲染期修改)
  const supersedePendingOpen = useCallback(() => {
    openSeqRef.current += 1;
    discoveryDecisionRef.current = sessionKey;
  }, [sessionKey]);
  const openDiscover = useCallback((opts) => {
    supersedePendingOpen();
    // 直接挂 onClick 时 opts 是事件对象,没有 shape 键 → 取当前容器
    setDiscoverShape(opts?.shape ?? modeRef.current);
    setDiscover(true);
  }, [supersedePendingOpen]);
  const closeDiscover = useCallback(() => {
    setDiscover(false);
  }, []);
  // ── 源合集(策展合集):发现页「源 ⇄ 合集」视图的合集半边 ──
  // 目录来自 GET /api/reader/collections(轻载荷,成员卡数据由前端与 sources join);
  // discoverCollectionId 提升到本 hook(而非 DiscoverPage 局部态)是为移动端返回键:
  // MobileReader 需要把「合集详情」注册为独立历史层,返回先退详情再退发现页。
  const [collections, setCollections] = useState([]);
  const [discoverCollectionId, setDiscoverCollectionId] = useState(null);
  const [collectionPinningId, setCollectionPinningId] = useState(null);
  const [shapePinning, setShapePinning] = useState(null);
  const shapePinningRef = useRef(null);

  const [searchInput, setSearchInputState] = useState('');
  const [tagSearch, setTagSearch] = useState(null);
  const [searchOpen, setSearchOpen] = useState(false); // 「搜索」开合中栏搜索行

  const setSearchInput = useCallback((value) => {
    setSearchInputState(value);
    setTagSearch(null);
  }, []);
  const searchForTag = useCallback((tag) => {
    const search = analysisTagSearch(tag);
    if (!search) return;
    supersedePendingOpen();
    setSearchOpen(true);
    setSearchInputState(search.label);
    setTagSearch(search);
    setActiveCustomInterestId(null);
    if (activeCustomInterestId) setScopeState((prev) => ({ ...prev, axis: 'subscribed' }));
  }, [supersedePendingOpen, activeCustomInterestId]);

  // ── 容器模型(Folo 语义):文章/播客/社交是三个内容宇宙,各自渲染形态不同 ──
  // 'article'(默认) | 'podcast' | 'social'。选中源=在容器内收窄(mode 与 activeSourceId
  // 共存,轨钮保持点亮);点源自动跳入该源所属容器。issue #178 撤销「动态」容器并入文章,
  // 版本更新改由条目的内容类型呈现为紧凑行。
  // (「今日」跨宇宙混合流已取缔:它用文章形态渲染推文,违反容器模型的前提——
  //  三个宇宙渲染形态不同才需要分容器;各容器默认倒序 + 未读体系已能回答「最近/未看」。)
  const [mode, setMode] = useState('article');
  // 切容器同批读回该容器记住的过滤面板(同一次 setState 批次,不产生「旧 scope × 新容器」的中间请求)
  const applyMode = useCallback((nextMode) => {
    setMode(nextMode);
    setScopeState(readStoredScope(scopeUserRef.current, nextMode));
  }, []);
  useEffect(() => { modeRef.current = mode; }, [mode]);   // modeRef 声明在发现页块(openDiscover 也读它)

  // ── 未读体系 ──
  // 计数来自 GET /api/reader/unread-counts(挂载即拉一次以校准水位,随后 60s 轻轮询);
  // 条目未读标记来自列表接口的 with_unread 页级标记 + 本会话逐篇覆盖(readOverrides)。
  const [unreadBySource, setUnreadBySource] = useState({});
  const [unreadOnly, setUnreadOnly] = useState(false);   // 只看未读
  // 本会话逐篇覆盖:id → true(已读)/false(未读)。打开=覆盖已读(标题即转已读态);
  // 手动「标为未读」=覆盖未读(标题复原未读态)。无覆盖时以服务端 article.unread 为准。
  const [readOverrides, setReadOverrides] = useState(() => new Map());
  const readOverridesRef = useRef(new Map());
  const readToggleSeqRef = useRef(0);   // 手动标读 / 标未读的次数:兴趣轴读态校准据此认出响应在途期间的新改动
  const [markingRead, setMarkingRead] = useState(false);
  const [paneReadToggling, setPaneReadToggling] = useState(false);
  const [socialReadToggling, setSocialReadToggling] = useState(null); // 社交流按条标读中的 id
  // 「有 N 篇新文章」提示:相邻两次轮询同视图未读数的正增量累计;切视图/刷新列表归零。
  const [freshCount, setFreshCount] = useState(0);
  const prevScopeUnreadRef = useRef(null);

  // 主列表的窗口(条目 / 总数 / 加载态 / 滚动容器 / 哨兵);加载器在下方类型筛选之后接上(hooks/useArticleList)
  const listWindow = useListWindow();
  const {
    articles, setArticles, articlesTotal, setArticlesTotal, articlesLoading, loadingMore, listRef, sentinelRef,
  } = listWindow;
  // 主列表之外的列表实例(手机订阅 Tab 的推入页)登记在这里:正文回读 / 摘要 / 收藏 / 按源标读同步过去,
  // 各实例的查询与滚动位置互不改写(utils/articleList.createListRegistry)
  const [listRegistry] = useState(createListRegistry);
  const [activeArticle, setActiveArticle] = useState(null);  // 轻量列表项（meta/标题/收藏态即时渲染）
  const [activeBody, setActiveBody] = useState(null);        // 选中文章的全文正文（按需拉取）
  const [activeBodyLoading, setActiveBodyLoading] = useState(false);
  const [pinningId, setPinningId] = useState(null);
  const [shareOpen, setShareOpen] = useState(false);   // 分享浮层（切文章时关闭，见下方 effect）
  const deepLinkKeepRef = useRef(false);               // 深链落地中:作用域清场保留右栏(见 useLayoutEffect)

  // ── 用户面 AI · 译为中文（问答浮层已抽到 ReaderAiPanel，自持其状态）──
  // 正文任务带回的中文标题就地回填当前文章与列表行的 title_zh(issue #218):不为标题另发请求,
  // 阅读窗与列表行随偏好统一显示。
  const patchTitleZh = useCallback((id, resultTitle) => {
    const apply = (item) => {
      if (!item || item.id !== id) return item;
      const zh = titleZhFromResult(item, resultTitle);
      return zh && zh !== item.title_zh ? { ...item, title_zh: zh } : item;
    };
    setActiveArticle((prev) => apply(prev));
    setArticles((prev) => {
      const next = prev.map(apply);
      return next.some((item, index) => item !== prev[index]) ? next : prev;
    });
    listRegistry.patch(id, apply);
  }, [setArticles, listRegistry]);
  const {
    showTranslation, translating, hasTranslation, translationReady, translatedBody, translatedTitle,
    translation, handleTranslate, resumeTranslation, restartTranslation,
  } = useArticleTranslation(activeArticle?.id, aiEnabled, showToast, patchTitleZh);

  // ── 用户面 AI · 推文翻译(issue #84):社交流逐卡开合,桌面卡片 / 右键菜单 / 移动长按共用一份 ──
  // id → { status: 'loading' | 'done' | 'error' | 'quota', open, text, quoted, message, sig, until }
  // sig 是请求时的原文签名(原文变了旧状态作废),until 是 quota 的恢复时刻(服务端 Retry-After 换算)
  const [socialTranslations, setSocialTranslations] = useState({});
  const socialTranslationsRef = useRef(socialTranslations);
  useEffect(() => { socialTranslationsRef.current = socialTranslations; }, [socialTranslations]);
  // 额度用尽到点恢复(检视 R1-03 / 复检):定时器排到最早的恢复时刻,页面重新可见时再清一次
  const nextQuotaExpiry = nextSocialQuotaExpiry(socialTranslations);
  useEffect(() => {
    if (nextQuotaExpiry == null) return undefined;
    const purge = () => setSocialTranslations((prev) => purgeExpiredSocialQuota(prev));
    const timer = setTimeout(purge, Math.max(0, nextQuotaExpiry - Date.now()) + 500);
    const onVisible = () => { if (document.visibilityState === 'visible') purge(); };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [nextQuotaExpiry]);

  // ── 用户面 AI · 要点摘要(正文顶部「哆啦美速读」卡;缓存 id → 摘要)──
  const [activeSummary, setActiveSummary] = useState(null);
  const [summarizing, setSummarizing] = useState(false);
  const summaryCacheRef = useRef(new Map());

  // 正文缓存（id → content）+ 「最新选中 id」防竞态：快速连点时丢弃晚到的过期正文响应
  const bodyCacheRef = useRef(new Map());
  const activeIdRef = useRef(null);
  // hover 预取(体验二波 A4):悬停 150ms 即预拉正文进缓存,点击零等待——「丝滑」的实质。
  const prefetchTimerRef = useRef(null);
  const prefetchPromisesRef = useRef(new Map());
  const collectionsLoadedKeyRef = useRef('');

  const revokeArticleAccess = useCallback((id) => {
    bodyCacheRef.current.delete(id); summaryCacheRef.current.delete(id);
    setArticles((items) => items.filter((item) => item.id !== id));
    listRegistry.patch(id, (item) => ({ ...item, content: null, interest_matches: [], interest_hits: [] }));
    if (activeIdRef.current === id) {
      activeIdRef.current = null;
      setActiveArticle(null); setActiveBody(null); setActiveSummary(null); setActiveBodyLoading(false);
    }
  }, [setArticles, listRegistry]);

  // ── 源目录 ──
  const loadSources = useCallback(async () => {
    const state = sourcesRequestRef.current;
    const ownerKey = sessionKey;
    state.ownerKey = ownerKey;
    const seq = ++state.seq;
    setSourcesLoading(true);
    setSourcesLoadState({ ownerKey, status: 'loading' });
    try {
      const data = await fetchReaderSources();
      if (seq !== state.seq || state.ownerKey !== ownerKey) return;
      setSources(data.sources || []);
      setSubscribedIds(new Set(data.subscribed_source_ids || []));
      setSourcesLoadState({ ownerKey, status: 'ready' });
    } catch (error) {
      if (seq !== state.seq || state.ownerKey !== ownerKey) return;
      setSourcesLoadState({ ownerKey, status: 'error' });
      showToast(error.message || '获取内容源目录失败', 'error');
    } finally {
      if (seq === state.seq && state.ownerKey === ownerKey) setSourcesLoading(false);
    }
  }, [showToast, sessionKey]);

  useEffect(() => {
    loadSources();
    const state = sourcesRequestRef.current;
    return () => { state.seq += 1; };
  }, [loadSources]);

  // 合集目录(策展注册表直出,低频变化):仅发现页「合集」视图消费,推迟至首次打开发现页再拉取(issue #358 Wave P1);
  // 失败不记已载入,下次再开可重试。
  useEffect(() => {
    if (!discover || collectionsLoadedKeyRef.current === sessionKey) return undefined;
    let cancelled = false;
    fetchReaderCollections()
      .then((data) => {
        if (cancelled) return;
        collectionsLoadedKeyRef.current = sessionKey;
        setCollections(data.collections || []);
      })
      .catch(() => { /* 非关键路径,静默 */ });
    return () => { cancelled = true; };
  }, [discover, sessionKey]);

  // 离开发现页即退出合集详情(下次进入回到发现页默认视图)
  useEffect(() => {
    if (!discover) {
      setDiscoverCollectionId(null);
    }
  }, [discover]);

  // 进入阅读器先取一次收藏 ID 集合，让订阅/来源视图的文章卡也能显示收藏态。
  const loadFavoriteIds = useCallback(async () => {
    if (isGuest) return; // 游客没有收藏
    try {
      const data = await fetchFavorites({}, 1, 0);
      setFavoriteIds(new Set(data.favorite_ids || []));
    } catch { /* 收藏态非关键路径，静默失败 */ }
  }, [isGuest]);

  useEffect(() => { loadFavoriteIds(); }, [loadFavoriteIds]);

  // source_id → 形态('article'|'social'|'podcast'),目录未含的源按文章形兜底
  // (声明在未读逻辑之前:applyUnreadCounts 的视图口径依赖它)。readerShapeOf 把旧值
  // bulletin 折叠进文章——不可再按「非某某即 article」二分,那会把社交源误归文章容器。
  const sourceShapeMap = useMemo(() => {
    const map = {};
    for (const s of sources) map[s.source_id] = readerShapeOf(s);
    return map;
  }, [sources]);

  const shapeOfSource = useCallback(
    (sid) => sourceShapeMap[sid] || 'article',
    [sourceShapeMap],
  );

  // ── 未读计数:应用响应 + 正增量检测(驱动「有 N 篇新文章」提示条)──
  const applyUnreadCounts = useCallback((data) => {
    const bySource = data.by_source || {};
    setUnreadBySource(bySource);
    if (favOnly || scope.axis !== 'subscribed') return; // 收藏过滤中 / 兴趣轴(全站,未读计数只覆盖订阅源)不做新内容提示
    // 范围口径:单源看该源;容器聚合看本容器形态
    const scopeCount = activeSourceId
      ? (bySource[activeSourceId] || 0)
      : Object.entries(bySource).reduce(
          (sum, [sid, n]) => sum + (shapeOfSource(sid) === mode ? n : 0),
          0,
        );
    const prev = prevScopeUnreadRef.current;
    prevScopeUnreadRef.current = scopeCount;
    if (prev !== null && scopeCount > prev) setFreshCount((c) => c + (scopeCount - prev));
  }, [activeSourceId, favOnly, scope.axis, mode, shapeOfSource]);

  const loadUnreadCounts = useCallback(async () => {
    try {
      applyUnreadCounts(await fetchUnreadCounts());
    } catch { /* 未读计数非关键路径,静默失败,等下个轮询周期 */ }
  }, [applyUnreadCounts]);

  // 挂载即拉一次(顺带校准存量订阅的水位),此后 60s 轻轮询;标签页不可见时跳过请求。
  usePolling(loadUnreadCounts, UNREAD_POLL_MS);

  // 搜索防抖
  const debouncedSearchInput = useDebouncedValue(searchInput, 300);
  // Tag clicks are immediate; typing stays debounced. Derive the query so a
  // quick clear/navigation before the debounce fires cannot leave a stale label.
  const searchQuery = tagSearch?.label || (searchInput.trim() ? debouncedSearchInput.trim() : '');

  const sourceNameMap = useMemo(() => {
    const map = {};
    for (const s of sources) map[s.source_id] = s.name || s.source_id;
    return map;
  }, [sources]);

  // source_id → 完整源对象(条目首行/crumb 的 LogoMark 锚点用)
  const sourceMap = useMemo(() => {
    const map = {};
    for (const s of sources) map[s.source_id] = s;
    return map;
  }, [sources]);

  // 当前选中源被临时隐藏(「暂不可用」):已订阅条目留在源栏,内容不再交付——
  // 列表请求就地短路成空态,保证 admin/读者两种会话在阅读器里同观感。
  const activeSourceHidden = !!(activeSourceId && sourceMap[activeSourceId]?.hidden);

  // 发现页目录不含暂不可用源(已订阅者仅在源栏保留退订/等待入口,不再对外招订)
  const discoverSources = useMemo(() => sources.filter((s) => !s.hidden), [sources]);

  const subscribedSources = useMemo(
    () => sources
      .filter(s => subscribedIds.has(s.source_id))
      .sort((a, b) => (b.count || 0) - (a.count || 0)),
    [sources, subscribedIds],
  );

  // 社交源集合(仅用于平台角标计数;分组统一走 sidebarGroups)
  const socialSources = useMemo(
    () => subscribedSources.filter((s) => shapeOfSource(s.source_id) === 'social'),
    [subscribedSources, shapeOfSource],
  );

  // 平台由 source 透出,兜底取 source_id 前缀(x_karpathy / mastodon_xxx)
  const platformOfSource = useCallback(
    (s) => s.platform || (s.source_id || '').split('_')[0] || '',
    [],
  );

  // 已订阅的平台数 —— 决定卡片是否挂平台角标(单平台时每卡同一图标是纯噪声)
  const platformCount = useMemo(
    () => new Set(socialSources.map(platformOfSource).filter(Boolean)).size,
    [socialSources, platformOfSource],
  );

  // 未读按形态拆分:驱动视图轨口径与源栏头的未读总数
  const unreadByShape = useMemo(() => {
    const totals = { article: 0, social: 0, podcast: 0 };
    for (const [sid, n] of Object.entries(unreadBySource)) totals[shapeOfSource(sid)] += n;
    return totals;
  }, [unreadBySource, shapeOfSource]);

  // 当前列表范围的未读小计(条目列头读数)
  const scopeUnread = useMemo(() => {
    if (favOnly) return 0;
    if (activeSourceId) return unreadBySource[activeSourceId] || 0;
    return unreadByShape[mode] || 0;
  }, [favOnly, activeSourceId, unreadBySource, unreadByShape, mode]);

  // 社交容器:整幅卡片流(SocialFlow),不走条目列+阅读窗的四带式
  const socialView = mode === 'social';
  // 播客容器仍采用「条目列 + 详情窗」，但条目和详情顶部使用音频专属呈现。
  const podcastView = mode === 'podcast';

  // 源栏分组(全站统一「信息角色」单轴):当前容器(shape=mode)的源按角色分组,空组不渲染。
  // 形态已由左侧视图轨容器承担,组头只表角色——文章=官方/媒体/个人/榜单,
  // 社交=官方/个人。各容器共用一套逻辑,不再各写一份。
  const sidebarGroups = useMemo(() => {
    const buckets = {};
    for (const s of subscribedSources) {
      if (shapeOfSource(s.source_id) !== mode) continue;
      const role = sourceRoleOf(s);
      (buckets[role] ||= []).push(s);
    }
    return SOURCE_ROLES
      .map((r) => ({ ...r, list: buckets[r.key] || [] }))
      .filter((g) => g.list.length > 0);
  }, [subscribedSources, shapeOfSource, mode]);

  const hasNoSubscriptions = !sourcesLoading && subscribedSources.length === 0;

  // 同一会话的两个目录都已确认后，仅为尚未选择阅读范围的用户引导一次。
  // 网络错误不是空兴趣；后续刷新不能覆盖用户已经进行的导航。
  useEffect(() => {
    if (discoveryDecisionRef.current === sessionKey || initialArticleId
      || sourcesLoadState?.ownerKey !== sessionKey || sourcesLoadState.status !== 'ready'
      || interestsLoadState?.ownerKey !== sessionKey
      || !['ready', 'disabled'].includes(interestsLoadState.status)) return;
    discoveryDecisionRef.current = sessionKey;
    if (hasNoSubscriptions && !hasInterests) openDiscover({ shape: 'all' });
  }, [sessionKey, initialArticleId, sourcesLoadState, interestsLoadState, hasNoSubscriptions, hasInterests, openDiscover]);

  // ── hover 预取正文(A4):150ms 去抖;命中缓存/进行中/无 id 都不发 ──
  const cancelPrefetch = useCallback(() => {
    if (prefetchTimerRef.current) {
      clearTimeout(prefetchTimerRef.current);
      prefetchTimerRef.current = null;
    }
  }, []);

  const fetchArticleShared = useCallback((id) => {
    const existing = prefetchPromisesRef.current.get(id);
    if (existing) return existing;
    const tracked = fetchArticle(id, { withInterest: true })
      .then((data) => {
        bodyCacheRef.current.set(id, data?.content || '');
        return data;
      });
    tracked
      .catch(() => { /* 独立预取分支静默:selectArticle / openArticleById 自己在调用链 catch */ })
      .finally(() => {
        if (prefetchPromisesRef.current.get(id) === tracked) prefetchPromisesRef.current.delete(id);
      });
    prefetchPromisesRef.current.set(id, tracked);
    return tracked;
  }, []);

  const schedulePrefetch = useCallback((article) => {
    const id = article?.id;
    if (!id) return;
    cancelPrefetch();
    prefetchTimerRef.current = setTimeout(() => {
      prefetchTimerRef.current = null;
      prefetchReaderMarkdownSpeculative();
      if (id === activeIdRef.current || article.content != null || bodyCacheRef.current.has(id) || prefetchPromisesRef.current.has(id)) return;
      fetchArticleShared(id);
    }, 150);
  }, [cancelPrefetch, fetchArticleShared]);

  // ── 选中文章 → 按需拉全文 ──
  // 列表项已不含正文（include_content=false），正文缓存先渲染，详情仍回读最新状态；
  // 回来时比对最新选中 id，丢弃过期响应。freshDetail=true 表示调用方(openArticleById)刚拉完完整详情,免二次重复 GET。
  const selectArticle = useCallback((article, { freshDetail = false } = {}) => {
    cancelPrefetch();
    supersedePendingOpen();
    const prevId = activeIdRef.current;
    setActiveArticle(article);
    setShareOpen(false);   // 分享浮层属于「上一篇」,换篇即收

    const id = article?.id || null;
    activeIdRef.current = id;
    if (id) loadReaderMarkdownView().catch(() => {});
    // 主动打开一篇新文章即记一次阅读（同篇连点不重复计；fire-and-forget）。
    // 后端同一请求里双写计量+逐篇已读状态;此处同步做乐观清点:标题即转已读态、未读数-1。
    if (id && id !== prevId) {
      // 上报成功即回填全站累计阅读数(含本次),阅读窗 meta 行就地刷新;失败静默。
      recordArticleRead(id).then((res) => {
        if (typeof res?.read_count === 'number') {
          setActiveArticle((prev) => (prev?.id === id ? { ...prev, read_count: res.read_count } : prev));
        }
      }).catch(() => {});
      const override = readOverridesRef.current.get(id);
      const wasUnread = override === undefined ? !!article.unread : !override;
      if (wasUnread) {
        readOverridesRef.current.set(id, true);
        setReadOverrides(new Map(readOverridesRef.current));
        const sid = article.source_id;
        setUnreadBySource((prev) => {
          const n = prev[sid] || 0;
          return n > 0 ? { ...prev, [sid]: n - 1 } : prev;
        });
      }
    }
    // 摘要:会话缓存 → 列表条目自带的 summary_zh(服务端缓存)→ 空(显示生成入口)
    setSummarizing(false);
    setActiveSummary(id ? preferredAnalysisSummary(
      summaryCacheRef.current.get(id),
      article.summary_zh,
    ) : null);
    if (!id) { setActiveBody(null); setActiveBodyLoading(false); return; }
    if (freshDetail) {
      const freshBody = article.content || '';
      bodyCacheRef.current.set(id, freshBody);
      setArticles((prev) => prev.map((item) => (
        item.id === id ? withFreshAnalysis(item, article) : item
      )));
      listRegistry.patch(id, (item) => withFreshAnalysis(item, article));
      setActiveBody(freshBody);
      setActiveBodyLoading(false);
      return;
    }
    const cached = bodyCacheRef.current.get(id);
    const knownBody = article.content ?? cached;
    setActiveBody(knownBody ?? null);
    setActiveBodyLoading(knownBody === undefined);
    // 正文缓存不代表导读状态仍新鲜:换篇再回来也必须回读详情;与 hover / 按 id 打开共用同一在途登记防 <150ms 竞态双发(Codex P2-1)。
    fetchArticleShared(id)
      .then((data) => {
        const body = data?.content || '';
        bodyCacheRef.current.set(id, body);
        if (activeIdRef.current === id) {
          // 详情响应同时补齐收藏列表未必具备的媒体/分析投影；列表项已有的
          // 乐观 read_count 等字段仍由浅合并保留。
          setActiveArticle((prev) => (
            prev?.id === id
              ? withFreshAnalysis({ ...prev, ...(data?.podcast ? { podcast: data.podcast } : {}) }, data)
              : prev
          ));
          setArticles((prev) => prev.map((item) => (
            item.id === id ? withFreshAnalysis(item, data) : item
          )));
          listRegistry.patch(id, (item) => withFreshAnalysis(item, data));
          setActiveSummary(preferredAnalysisSummary(
            summaryCacheRef.current.get(id),
            data?.summary_zh,
          ));
          setActiveBody(body);
          setActiveBodyLoading(false);
        }
      })
      .catch((error) => {
        if (error.name === 'AbortError') return;
        if (error.status === 403 || error.status === 404) {
          revokeArticleAccess(id);
          return;
        }
        if (activeIdRef.current === id) {
          // 状态回读失败也保留已经可读的正文,不因新增回读把缓存文章清空。
          setActiveBody(knownBody ?? null);
          setActiveBodyLoading(false);
          showToast(error.message || (knownBody === undefined ? '获取文章正文失败' : '状态刷新失败，请稍后重试'), 'error');
        }
      });
  }, [showToast, cancelPrefetch, supersedePendingOpen, fetchArticleShared, setArticles, listRegistry, revokeArticleAccess]);

  // ── AI · 要点摘要(结果双层缓存:服务端 extensions_json + 本会话 Map)──
  const handleSummarize = useCallback(async () => {
    const id = activeArticle?.id;
    if (!id || summarizing) return;
    setSummarizing(true);
    try {
      const data = await summarizeArticle(id);
      summaryCacheRef.current.set(id, data.summary);
      if (activeIdRef.current === id) setActiveSummary(data.summary);
      // 列表条目同步带上摘要,卡片摘要行即时更新
      setArticles((prev) => prev.map((a) => (a.id === id ? { ...a, summary_zh: data.summary } : a)));
      listRegistry.patch(id, (a) => ({ ...a, summary_zh: data.summary }));
    } catch (error) {
      showToast(error.message || '摘要生成失败，请稍后重试', 'error');
    } finally {
      if (activeIdRef.current === id) setSummarizing(false);
    }
  }, [activeArticle, summarizing, showToast, setArticles, listRegistry]);

  // 点播等会改 podcast.premium_guide / condensed_audio_url 的动作后，主动拉一次详情
  // 以便状态徽标立刻切换；后续仍由 analysisNeedsPolling 续轮询。
  const refreshActiveArticle = useCallback(async (requestedId) => {
    const id = requestedId || activeIdRef.current;
    if (!id) return null;
    try {
      const data = await fetchArticle(id, { withInterest: true });
      setActiveArticle((current) => (
        current?.id === id ? withFreshAnalysis(current, data) : current
      ));
      setArticles((prev) => prev.map((item) => (
        item.id === id ? withFreshAnalysis(item, data) : item
      )));
      listRegistry.patch(id, (item) => withFreshAnalysis(item, data));
      return data;
    } catch (error) {
      if (error.status === 403 || error.status === 404) revokeArticleAccess(id);
      return null;
    }
  }, [setArticles, listRegistry, revokeArticleAccess]);

  // ── 内容类型筛选(issue #178)──
  // 只在文章容器出现,单选。选中值绑定在「当时的作用域」上:切容器 / 源 / 轴 / 收藏 / 标签后
  // 同一帧即派生为空(不会先发一次「旧类型 × 新范围」的请求),并在渲染期永久清除——
  // 返回原作用域不复活旧筛选(codex R1 #3)。不必在每个导航入口逐一清零;
  // 作用域 key 不变的导航(按 id 打开同源文章)在 openArticleById 里显式清除。
  // 选项来自列表首页附带的分面计数(kind_facets,不含 kind 自身的同一范围),不从当前页推导。
  const kindScopeKey = JSON.stringify([mode, activeSourceId, activeTagId, activeCustomInterestId, scope.axis, scope.favorite]);
  const [kindChoice, setKindChoice] = useState(EMPTY_KIND_CHOICE);
  const reconciledKindChoice = reconcileKindChoice(kindChoice, kindScopeKey);
  if (reconciledKindChoice !== kindChoice) setKindChoice(reconciledKindChoice);
  const kindFilter = mode === 'article' ? kindFilterFor(kindChoice, kindScopeKey) : '';
  const setKindFilter = useCallback((kind) => {
    setKindChoice({ key: kindScopeKey, kind: kind || '' });
  }, [kindScopeKey, setKindChoice]);
  const [guideChoice, setGuideChoice] = useState({ key: '', value: '' });
  if (guideChoice.key && guideChoice.key !== kindScopeKey) setGuideChoice({ key: '', value: '' });
  const podcastGuideFilter = mode === 'podcast' && searchOpen && guideChoice.key === kindScopeKey
    ? guideChoice.value : '';
  const setPodcastGuideFilter = useCallback((value) => {
    setGuideChoice({ key: kindScopeKey, value });
  }, [kindScopeKey]);
  // gen = 列表首页加载代次:分析轮询的分面增量只应用到它开始时的那一代(见 refreshAnalysisStates)
  const [kindFacets, setKindFacets] = useState({ key: '', gen: 0, items: [] });

  // ── 文章列表(主列表实例;列表本身在 hooks/useArticleList,issue #230 批 3a 拆出,手机推入页另起一个实例)──
  // 查询对象的身份 = 作用域:任一字段(含 scope 对象本身)换了即清场重拉,与拆分前 loadArticles 的依赖同一组
  const listQuery = useMemo(
    () => ({ activeSourceId, activeTagId, activeCustomInterestId, interestCapabilities, interestRevision, sessionKey, interestUnion, customInterestUnavailable, mode, scope, tagSearch, searchQuery, unreadOnly, kindFilter, podcastGuideFilter }),
    [activeSourceId, activeTagId, activeCustomInterestId, interestCapabilities, interestRevision, sessionKey, interestUnion, customInterestUnavailable, mode, scope, tagSearch, searchQuery, unreadOnly, kindFilter, podcastGuideFilter],
  );
  // 换作用域清场:清右栏(深链落地那一次保留——分享深链要「切作用域 + 选中该篇」一次完成,
  // 而清场会把刚 selectArticle 的右栏立刻抹掉);新内容增量检测重新起算
  const onListScopeReset = useCallback(() => {
    if (deepLinkKeepRef.current) {
      deepLinkKeepRef.current = false;
    } else {
      setActiveArticle(null);
      setActiveBody(null);
      setActiveBodyLoading(false);
      activeIdRef.current = null;
    }
    prevScopeUnreadRef.current = null;
    setFreshCount(0);
  }, []);
  // 分析轮询顺带刷新正在读的那篇(列表外的也刷)与它的摘要
  const onListPolled = useCallback((updates) => {
    setActiveArticle((current) => (
      current?.id && updates.has(current.id)
        ? withFreshAnalysis(current, updates.get(current.id))
        : current
    ));
    const selectedId = activeIdRef.current;
    if (selectedId && updates.has(selectedId)) {
      setActiveSummary(preferredAnalysisSummary(
        summaryCacheRef.current.get(selectedId),
        updates.get(selectedId)?.summary_zh,
      ));
    }
  }, []);
  const onListFresh = useCallback(() => setFreshCount(0), []);
  const onListReplaced = useCallback(() => {
    prevScopeUnreadRef.current = null;
    if (activeIdRef.current) refreshActiveArticle(activeIdRef.current);
  }, [refreshActiveArticle]);
  const interestListUnavailable = blockedInterestQuery(listQuery);
  const { loadArticles, handleLoadMore, hasMore, refreshReadState, pageFailed } = useListLoader(listWindow, {
    query: listQuery,
    hidden: activeSourceHidden,
    showToast,
    kindFacets: { enabled: mode === 'article', key: kindScopeKey, state: kindFacets, setState: setKindFacets },
    pollPaused: discover,
    selected: activeArticle,
    selectedIdRef: activeIdRef,
    onPolled: onListPolled,
    onWindowFresh: onListFresh,
    onWindowReplaced: onListReplaced,
    onScopeReset: onListScopeReset,
  });
  // 分面只认当前作用域的那一份(切范围后旧计数不残留到新列表头)
  const kindFacetItems = kindFacets.key === kindScopeKey ? kindFacets.items : [];

  // ── 订阅 / 取消订阅 ──
  const applyResult = (result) => {
    const nextSubscribedIds = new Set(result.subscribed_source_ids || []);
    setSubscribedIds(nextSubscribedIds);

    // 发现页直接渲染 sources 里的全站订阅人数；同步目标源的订阅态与计数，
    // 避免按钮已经切换、人数仍停留在目录首次加载时的快照。
    setSources((current) => current.map((source) => {
      if (source.source_id !== result.source_id) return source;
      const wasSubscribed = Boolean(source.subscribed);
      const subscribed = nextSubscribedIds.has(source.source_id);
      if (wasSubscribed === subscribed) return source;
      return {
        ...source,
        subscribed,
        subscriber_count: Math.max(
          0,
          Number(source.subscriber_count || 0) + (subscribed ? 1 : -1),
        ),
      };
    }));
  };

  // 订阅集合变化后，若正看聚合视图需显式重拉（loadArticles 已不依赖 subscribedIds，
  // 故不会自动刷新）；看具体来源时由 activeSourceId 变化驱动，无需在此处理。
  const refreshAggregateIfActive = () => {
    if (!activeSourceId) loadArticles(0, false);
  };

  // 游客拦截:返回 true 表示已弹登录提示、调用方就此停下;登录后回到哪里由 App 按眼前正在看的那篇决定
  const guestBlocked = (action, detail = {}) => {
    if (!isGuest) return false;
    requestLogin(action, detail);
    return true;
  };

  const handleSubscribe = async (source) => {
    if (guestBlocked('subscribe', { name: source?.name })) return;
    setPinningId(source.source_id);
    try {
      applyResult(await subscribeSource(source.source_id));
      refreshAggregateIfActive();
      loadUnreadCounts(); // 订阅集合变化,未读统计随之刷新
      showToast(`已订阅 ${source.name}`, 'success');
    } catch (error) {
      showToast(error.message || '订阅失败', 'error');
    } finally {
      setPinningId(null);
    }
  };

  const handleUnsubscribe = async (source) => {
    // 用户自定源的「退订」= 移除(退订+无人订阅即清理配置与文章);普通退订会留下
    // 无人订阅的孤儿配置行,故两个入口(源栏减号/右键菜单)统一走移除路径。
    if (guestBlocked('unsub')) return;
    if (source.user_source) return handleRemoveCustomSource(source);
    setPinningId(source.source_id);
    try {
      applyResult(await unsubscribeSource(source.source_id));
      if (activeSourceId === source.source_id) setActiveSourceId(null);  // 改 activeSourceId → 自动重拉
      else refreshAggregateIfActive();
      loadUnreadCounts();
      showToast(`已取消订阅 ${source.name}`, 'success');
    } catch (error) {
      showToast(error.message || '取消订阅失败', 'error');
    } finally {
      setPinningId(null);
    }
  };

  // ── 用户自定源(v3.40):添加(建源+订阅+首抓)与移除(退订+无人订阅即清) ──
  // 添加错误直接上抛:AddCustomSourceModal 就地渲染错误文案(比 toast 更贴近表单)。
  const handleAddCustomSource = async (url, name, kind) => {
    if (guestBlocked('addsrc')) return null;
    const result = await createCustomSource(url, name, kind);
    if (result.status === 'exists') {
      // 撞中已收录的系统源:转普通订阅引导(该来源已在目录里)
      const existing = result.existing || {};
      if (!subscribedIds.has(existing.source_id)) {
        applyResult(await subscribeSource(existing.source_id));
        loadUnreadCounts();
        showToast(`该来源已收录,已订阅 ${existing.name || existing.source_id}`, 'success');
      } else {
        showToast(`该来源已收录且已订阅:${existing.name || existing.source_id}`, 'success');
      }
    } else {
      // 首抓已同步完成(v3.40 返修:添加响应等首抓落库,关浮层即可读),toast 如实带篇数
      showToast(
        result.first_fetch === 'failed'
          ? `已添加自定源 ${result.name},首次抓取失败,稍后自动重试`
          : `已添加自定源 ${result.name},收录 ${result.saved_count ?? 0} ${result.content_kind === 'podcast' ? '期' : '篇'}`,
        'success',
      );
    }
    loadSources();
    refreshAggregateIfActive();
    loadUnreadCounts();
    return result;
  };

  const handleRemoveCustomSource = async (source) => {
    setPinningId(source.source_id);
    try {
      const result = await removeCustomSource(source.source_id);
      setSubscribedIds(new Set(result.subscribed_source_ids || []));
      if (activeSourceId === source.source_id) setActiveSourceId(null);
      else refreshAggregateIfActive();
      loadSources();
      loadUnreadCounts();
      showToast(`已移除自定源 ${source.name || source.source_id}`, 'success');
    } catch (error) {
      showToast(error.message || '移除自定源失败', 'error');
    } finally {
      setPinningId(null);
    }
  };

  // ── 合集批量订阅/退订(批量动作,非持久绑定;见 docs/archive/source-collections-wave-plan.md)──
  // 批量结果不做逐源乐观调整(涉及多源订阅人数),直接重拉源目录校准订阅态与计数。
  const handleSubscribeCollection = async (collection) => {
    if (guestBlocked('subscribeAll')) return;
    setCollectionPinningId(collection.collection_id);
    try {
      const result = await subscribeCollection(collection.collection_id);
      setSubscribedIds(new Set(result.subscribed_source_ids || []));
      loadSources();
      refreshAggregateIfActive();
      loadUnreadCounts();
      const n = (result.added || []).length;
      showToast(n > 0 ? `已订阅「${collection.name}」的 ${n} 个源` : '合集内的源已全部订阅', 'success');
    } catch (error) {
      showToast(error.message || '订阅合集失败', 'error');
    } finally {
      setCollectionPinningId(null);
    }
  };

  const handleUnsubscribeCollection = async (collection) => {
    if (guestBlocked('unsub')) return;
    setCollectionPinningId(collection.collection_id);
    try {
      const result = await unsubscribeCollection(collection.collection_id);
      setSubscribedIds(new Set(result.subscribed_source_ids || []));
      const removed = result.removed || [];
      if (activeSourceId && removed.includes(activeSourceId)) setActiveSourceId(null);
      else refreshAggregateIfActive();
      loadSources();
      loadUnreadCounts();
      showToast(`已退订「${collection.name}」的 ${removed.length} 个源`, 'success');
    } catch (error) {
      showToast(error.message || '退订合集失败', 'error');
    } finally {
      setCollectionPinningId(null);
    }
  };

  // ── 按形态批量订阅:文章/播客共用一个服务端事务,前端不逐源发请求 ──
  const handleSubscribeShape = async (shape) => {
    if (guestBlocked('subscribeAll')) return;
    if (!['article', 'podcast'].includes(shape) || shapePinningRef.current !== null) return;
    shapePinningRef.current = shape;
    setShapePinning(shape);
    const deadline = createBulkSubscribeDeadline();
    const refreshWhenSettled = () => {
      void waitForBulkSubscribeSettlement(fetchSourceBatchSubscriptionStatus)
        .then((settled) => {
          if (!settled) return;
          loadSources();
          refreshAggregateIfActive();
          loadUnreadCounts();
        })
        .catch(() => { /* 后台校准失败留给下一次普通刷新 */ });
    };
    try {
      const result = await subscribeSourcesByShape(shape, { signal: deadline.signal });
      setSubscribedIds(new Set(result.subscribed_source_ids || []));
      loadSources();
      refreshAggregateIfActive();
      loadUnreadCounts();
      const n = (result.added || []).length;
      const label = shape === 'podcast' ? '播客源' : '文章源';
      showToast(n > 0 ? `已订阅 ${n} 个${label}` : `${label}已全部订阅`, 'success');
    } catch (error) {
      if (error?.name === 'AbortError' && deadline.didTimeout()) {
        refreshWhenSettled();
        showToast('批量订阅响应超时，结果可能已生效，正在刷新订阅状态', 'info');
      } else if (error?.status === 409) {
        refreshWhenSettled();
        showToast('上一批订阅仍在服务器处理中，完成后将自动刷新', 'info');
      } else {
        showToast(error.message || '批量订阅失败', 'error');
      }
    } finally {
      deadline.clear();
      shapePinningRef.current = null;
      setShapePinning(null);
    }
  };

  // ── 在读者面隐藏/恢复源(admin 会话的右键菜单入口;与节点管理检视器同一 API)──
  // 操作后重拉源目录:hidden 标记驱动源栏灰显与内容门控,不做本地乐观改。
  const handleToggleSourceHidden = async (source) => {
    const toHidden = !source.hidden;
    try {
      await setSourceVisibility(source.source_id, toHidden);
      showToast(toHidden ? '已在读者面隐藏该源' : '已恢复该源', 'success');
      loadSources();
      loadUnreadCounts();
    } catch (error) {
      showToast(error.message || '操作失败', 'error');
    }
  };

  // ── 收藏 / 取消收藏 ──
  // 返回切换后的收藏态(true / false);被拦下或失败返回 null
  const handleToggleFavorite = async (article, event) => {
    event?.stopPropagation();
    if (guestBlocked('favorite')) return null;
    const id = article.id;
    if (!id || favTogglingId === id) return null;
    const wasFav = favoriteIds.has(id);
    setFavTogglingId(id);
    // 乐观更新收藏态
    setFavoriteIds((prev) => {
      const next = new Set(prev);
      if (wasFav) next.delete(id); else next.add(id);
      return next;
    });
    try {
      const result = wasFav ? await removeFavorite(id) : await addFavorite(id);
      if (result.favorite_ids) setFavoriteIds(new Set(result.favorite_ids));
      // 收藏过滤中取消收藏 → 从当前列表移除
      if (favOnly && wasFav) {
        setArticles((prev) => prev.filter((a) => a.id !== id));
        setArticlesTotal((t) => Math.max(0, t - 1));
        if (activeArticle?.id === id) selectArticle(null);  // 移除的正是当前阅读项 → 清空右栏
      }
      if (wasFav) listRegistry.unfavorite(id);   // 推入页的「收藏」实例同样移出这一篇
      showToast(wasFav ? '已取消收藏' : '已收藏', 'success');
      return !wasFav;
    } catch (error) {
      // 回滚乐观更新
      setFavoriteIds((prev) => {
        const next = new Set(prev);
        if (wasFav) next.add(id); else next.delete(id);
        return next;
      });
      showToast(error.message || '操作失败', 'error');
      return null;
    } finally {
      setFavTogglingId(null);
    }
  };

  // ── 全部标读(当前范围:某来源 / 本容器 / 今日全订阅)──
  // 同一枚钮、同一份读态的两条写路:订阅轴(含单源)按源推水位;兴趣轴按范围逐篇写行——
  // 兴趣是跨源透镜,推水位会把源里未命中兴趣的文章一并标掉,越出读者看见的范围。
  // plan = { sourceId, shape, interest, tagId };listArticles 是发起标读的那个列表实例(主列表或手机推入页,
  // utils/articleList.pushMarkReadPlan)在列的条目。标完各实例一起对齐(codex 检视第 1 轮 P1-1:推入页标完回内容 Tab,
  // 主列表不能还挂着已读条目):来源 / 订阅全集按 markReadMatcher 把各实例里同范围的条目转已读;兴趣轴后端逐篇写、
  // 批次封顶,只有写满时发起实例在列的可乐观清点,其余实例(与没写满时的发起实例)按服务端读态静默校准;
  // 只看未读的实例(含发起者)一律重拉。
  const markListAllRead = async (plan, { listArticles = [] } = {}) => {
    if (markingRead || !plan || plan.customInterestId || (plan.interest && !plan.tagId && interestUnion)) return;
    setMarkingRead(true);
    try {
      const data = plan.interest
        ? await markScopeRead(plan.shape, plan.tagId)
        : await markAllRead(plan.sourceId, plan.sourceId ? null : plan.shape);
      const partial = Boolean(data?.has_more); // 兴趣轴批次封顶未写完:如实说,不谎称「已全部」
      // 后端返回更新后的统计
      prevScopeUnreadRef.current = null;
      applyUnreadCounts(data);
      const match = markReadMatcher(plan, { subscribedIds, shapeOf: shapeOfSource });
      const ids = partial ? [] : listArticles.map((a) => a.id);
      if (match) {
        for (const a of articles) if (match(a)) ids.push(a.id);
        ids.push(...listRegistry.idsWhere(match));
      }
      for (const id of ids) readOverridesRef.current.set(id, true);
      setReadOverrides(new Map(readOverridesRef.current));
      if (unreadOnly) loadArticles(0, false);   // 只看未读的视图应清空重拉
      listRegistry.reloadUnreadOnly();
      if (!match) calibrateReadState();
      showToast(partial ? '已标记一批,仍有未读,请再点一次' : '已全部标为已读', partial ? 'info' : 'success');
    } catch (error) {
      showToast(error.message || '标记已读失败', 'error');
    } finally {
      setMarkingRead(false);
    }
  };
  // 兴趣轴标读后的校准:不在只看未读的实例(主列表 + 推入页)静默重取窗口读态;服务端说已读、本会话却覆盖成未读的
  // (早先手动「标为未读」)撤掉覆盖,不再遮蔽服务端结果。本会话覆盖成已读的保留(打开即读的写入可能还在路上)
  // 校准在途期间读者又手动标过(复检 P2):那次改动比响应新,这一轮不撤任何覆盖
  const calibrateReadState = () => {
    const seq = readToggleSeqRef.current;
    const jobs = listRegistry.refreshReadState();
    if (!unreadOnly) jobs.push(refreshReadState());
    Promise.all(jobs).then((results) => {
      if (readToggleSeqRef.current !== seq) return;
      let changed = false;
      for (const flags of results) {
        for (const [id, unread] of flags) {
          if (!unread && readOverridesRef.current.get(id) === false) {
            readOverridesRef.current.delete(id);
            changed = true;
          }
        }
      }
      if (changed) setReadOverrides(new Map(readOverridesRef.current));
    });
  };
  // 主列表的范围(桌面列头 / 手机内容 Tab 页头的那枚钮;onClick 直接挂,忽略事件参数)
  const canMarkAllRead = !activeCustomInterestId && !(scope.axis === 'interest' && !activeTagId && interestUnion);
  const handleMarkAllRead = () => canMarkAllRead && markListAllRead(
    {
      sourceId: activeSourceId,
      shape: mode,
      interest: scope.axis === 'interest' && !activeSourceId,
      tagId: activeTagId,
      customInterestId: activeCustomInterestId,
    },
    { listArticles: articles },
  );

  // ── 按源全部标读(右键菜单入口:不依赖当前视图范围,按条目/源行携带的 source_id)──
  const markSourceAllRead = async (sourceId) => {
    if (!sourceId) return;
    try {
      const data = await markAllRead(sourceId, null);
      prevScopeUnreadRef.current = null;
      applyUnreadCounts(data);
      for (const a of articles) {
        if (a.source_id === sourceId) readOverridesRef.current.set(a.id, true);
      }
      // 其它列表实例(手机推入页)里该源的条目同样转已读;只看未读的实例重拉
      for (const id of listRegistry.idsOfSource(sourceId)) readOverridesRef.current.set(id, true);
      setReadOverrides(new Map(readOverridesRef.current));
      if (unreadOnly) loadArticles(0, false);
      listRegistry.reloadUnreadOnly();
      showToast('已全部标为已读', 'success');
    } catch (error) {
      showToast(error.message || '标记已读失败', 'error');
    }
  };

  // 刷新新到内容:重拉列表 + 未读统计(提示条点击)
  const retryInterestList = () => interestListUnavailable ? refreshInterests() : loadArticles(0, false);
  const handleRefreshFresh = () => {
    loadArticles(0, false);
    loadUnreadCounts();
  };

  // 逐篇已读态(覆盖优先,服务端标记兜底)
  const isArticleUnread = useCallback((article) => {
    if (!article?.id) return false;
    const override = readOverrides.get(article.id);
    return override === undefined ? !!article.unread : !override;
  }, [readOverrides]);

  // ── 手动标为已读/未读(显式覆盖,可撤销误触;不计阅读量)──
  // 阅读窗与社交流共用:社交流全文直出、没有「打开」动作,标读是它唯一的读态入口。
  const toggleArticleRead = useCallback(async (article) => {
    const id = article?.id;
    if (!id) return;
    const toUnread = !isArticleUnread(article); // 当前已读 → 标为未读;反之标为已读
    const sid = article.source_id;
    const bump = (delta) => {
      setUnreadBySource((prev) => {
        const n = Math.max(0, (prev[sid] || 0) + delta);
        return { ...prev, [sid]: n };
      });
      // 同步校正轮询基线,避免手动标未读被误判为「新文章到达」
      if (prevScopeUnreadRef.current !== null && (!activeSourceId || activeSourceId === sid)) {
        prevScopeUnreadRef.current = Math.max(0, prevScopeUnreadRef.current + delta);
      }
    };
    // 乐观更新 + 失败回滚
    readToggleSeqRef.current += 1;
    readOverridesRef.current.set(id, !toUnread);
    setReadOverrides(new Map(readOverridesRef.current));
    bump(toUnread ? 1 : -1);
    try {
      await (toUnread ? markArticleUnread(id) : markArticleRead(id));
    } catch (error) {
      readOverridesRef.current.set(id, toUnread);
      setReadOverrides(new Map(readOverridesRef.current));
      bump(toUnread ? -1 : 1);
      showToast(error.message || '操作失败', 'error');
    }
  }, [isArticleUnread, activeSourceId, showToast]);

  const handleTogglePaneRead = async () => {
    if (!activeArticle?.id || paneReadToggling) return;
    setPaneReadToggling(true);
    try {
      await toggleArticleRead(activeArticle);
    } finally {
      setPaneReadToggling(false);
    }
  };

  // 推文换语言。view 是调用方(那张卡 / 它的菜单)按自己所在列表算好的翻译视图(utils/socialTranslate.socialCardView)——
  // 这里不重新推导:同一条推文在搜索结果与订阅推入页里的默认语言可以不同,开关替谁推导都会和另一处对不上。
  // 有译文(随列表带回的,或本次会话翻出来的)只在本地切,不发请求;没有译文才向 AI 要——首次 / 失败后重试 /
  // 原文已变。额度用尽(429)当天留在 quota 态,不给重试。
  const toggleSocialTranslation = useCallback((article, view) => {
    const id = article?.id;
    if (!id || !view) return;
    const sig = socialTranslationSignature(article);
    const toggled = socialToggledEntry(view, sig);
    if (toggled) {
      // 记下这张卡的选择:之后它不再跟偏好走,直到原文变了(签名对不上)或页面重载
      setSocialTranslations((prev) => ({ ...prev, [id]: toggled }));
      return;
    }
    if (view.action !== 'request') return;
    // 回包只在该卡仍是同一签名的 loading 时落地:原文中途变了 / 旧请求晚到都不覆盖新状态(检视 R1-02);
    // next 为 null 表示回到可点状态(移除该卡条目)
    const settle = (next) => setSocialTranslations((prev) => {
      if (prev[id]?.status !== 'loading' || prev[id].sig !== sig) return prev;
      const rest = { ...prev };
      if (next) rest[id] = { ...next, sig };
      else delete rest[id];
      return rest;
    });
    setSocialTranslations((prev) => ({ ...prev, [id]: { status: 'loading', open: false, sig } }));
    translateSocialPost(id)
      .then((data) => settle({ status: 'done', open: true, text: data?.text || null, quoted: data?.quoted || null }))
      .catch((error) => {
        if (error?.status !== 429) {
          settle({ status: 'error', open: false, message: error?.message || '' });
          return;
        }
        const until = socialQuotaUntil(error.retryAfter);
        // 恢复时刻已过(零点前发出、零点后才回来的 429)就直接回到可点状态,不锁新一天
        settle(until > Date.now() ? { status: 'quota', open: false, until, message: error.message || '' } : null);
      });
  }, []);

  const handleToggleSocialRead = useCallback(async (article) => {
    if (!article?.id || socialReadToggling) return;
    setSocialReadToggling(article.id);
    try {
      await toggleArticleRead(article);
    } finally {
      setSocialReadToggling(null);
    }
  }, [socialReadToggling, toggleArticleRead]);

  // ── 上下文菜单 items(v3.28 桌面右键 / 移动长按动作单共用) ──
  // 三份清单同类项同位置:读态/收藏首组 → 链接类次组 → 重操作/破坏性末组(跨落点
  // 肌肉记忆)。动作全部复用既有函数(乐观更新/回滚/Toast 原样),菜单只是并联入口;
  // items 在 open 时闭包构建,天然携带最新读态/收藏态。弹出定位/长按手势由视图层持有。
  const isAdminSession = account?.role === 'admin';

  const copyWithToast = async (text, doneMessage) => {
    try {
      await copyText(text);
      showToast(doneMessage, 'success');
    } catch (error) {
      showToast(error.message || '复制失败', 'error');
    }
  };

  const buildArticleMenuItems = (article) => {
    const unread = isArticleUnread(article);
    const fav = favoriteIds.has(article.id);
    const isPodcast = Boolean(article?.podcast);
    return [
      { key: 'read', label: unread ? '标为已读' : '标为未读', icon: unread ? Check : Undo2, onClick: () => toggleArticleRead(article) },
      { key: 'fav', label: fav ? '取消收藏' : isPodcast ? '收藏播客' : '收藏文章', icon: fav ? StarOff : Star, onClick: () => handleToggleFavorite(article) },
      { type: 'sep' },
      { key: 'copy', label: '复制站内链接', icon: Link, onClick: () => copyWithToast(articleDeepLink(article.id), '已复制站内链接') },
      // disabled 不隐藏:菜单结构稳定,无 source_url 时降透明(§2 状态不靠颜色单独传达)
      { key: 'open', label: isPodcast ? '打开节目页面' : '打开原文', icon: ExternalLink, disabled: !article.source_url, onClick: () => window.open(article.source_url, '_blank', 'noopener') },
      { type: 'sep' },
      { key: 'markall', label: '标记该源全部已读', icon: CheckCheck, onClick: () => markSourceAllRead(article.source_id) },
    ];
  };

  const buildSourceMenuItems = (source) => {
    const items = [
      { key: 'markall', label: '全部标为已读', icon: CheckCheck, onClick: () => markSourceAllRead(source.source_id) },
      { key: 'open', label: '打开原站', icon: ExternalLink, disabled: !source.base_url, onClick: () => window.open(source.base_url, '_blank', 'noopener') },
    ];
    if (isAdminSession) {
      items.push(
        { type: 'sep' },
        { type: 'label', text: '管理' },
        { key: 'hide', label: source.hidden ? '在读者面恢复' : '在读者面隐藏', icon: source.hidden ? Eye : EyeOff, onClick: () => handleToggleSourceHidden(source) },
      );
    }
    // 退订=破坏性末组红项;与源行悬停减号完全同行为,不加确认弹窗
    // (同一动作两个入口不该有两种确认策略)。用户自定源如实标「移除」——
    // 无其他订阅者时会连带删除其收录内容,handleUnsubscribe 内部已分流。
    items.push(
      { type: 'sep' },
      {
        key: 'unsub',
        label: source.user_source ? '移除自定源' : '退订此源',
        icon: Trash2, danger: true,
        onClick: () => handleUnsubscribe(source),
      },
    );
    return items;
  };

  // 菜单里的翻译视图与那张卡同一口径。context.searchQuery = 这条推文所在列表实例的搜索词:
  // 主列表不传(用主列表的),订阅推入页是另一个列表实例、没有搜索,要显式传空串。
  const { preferChinese } = useTitlePreference();
  const socialViewFor = (article, context = {}) => {
    const sig = socialTranslationSignature(article);
    return socialCardView({
      cached: socialCachedZh(article),
      entry: currentSocialTranslation(socialTranslations[article?.id], sig),
      preferChinese,
      aiEnabled,
      translatable: Boolean(sig),
      searchQuery: context.searchQuery ?? searchQuery,
      original: socialOriginalTexts(article),
    });
  };

  const buildSocialMenuItems = (article, context = {}) => {
    const unread = isArticleUnread(article);
    const fav = favoriteIds.has(article.id);
    // 语言项与卡片底栏同一个开关(issue #84 / #349):显示中文时是「显示原文」,否则「译为中文」;
    // 没有译文、也要不到(AI 不可用 / 这条不需要翻译)时不出这一项
    const view = socialViewFor(article, context);
    const translateItems = view.action || view.status
      ? [{
        key: 'translate',
        label: view.action === 'original' ? '显示原文' : '译为中文',
        icon: Sparkles,
        disabled: view.status === 'loading' || view.status === 'quota',
        onClick: () => toggleSocialTranslation(article, view),
      }]
      : [];
    return [
      { key: 'read', label: unread ? '标为已读' : '标为未读', icon: unread ? Check : Undo2, onClick: () => handleToggleSocialRead(article) },
      { key: 'fav', label: fav ? '取消收藏' : '收藏推文', icon: fav ? StarOff : Star, onClick: () => handleToggleFavorite(article) },
      ...translateItems,
      { type: 'sep' },
      // 链接组复制/打开的都是原推外链(社交卡无详情页语义),与卡上时间戳外链同目标
      { key: 'copy', label: '复制推文链接', icon: Link, disabled: !article.source_url, onClick: () => copyWithToast(article.source_url, '已复制推文链接') },
      { key: 'open', label: '打开原推', icon: ExternalLink, disabled: !article.source_url, onClick: () => window.open(article.source_url, '_blank', 'noopener') },
    ];
  };

  // ── 视图导航(容器语义):点容器钮=进入该容器聚合(源内时=回到聚合);搜索是叠加开关 ──
  // 任何内容导航都退出发现页(发现是与容器并列的一级视图,占据 条目列+阅读窗)
  const goView = (v) => {
    supersedePendingOpen();
    setDiscover(false);
    applyMode(v); // 轴与收藏按容器记住,点容器钮不重置它——只清下钻项与搜索
    setActiveSourceId(null);
    setActiveTagId(null); setActiveCustomInterestId(null);
    setSearchOpen(false);
    setGuideChoice({ key: '', value: '' });
    setSearchInput('');
  };
  // 单源=来源轴的下钻:源所属容器自动点亮。从发现页预览 / 文章行源名进来时可能停在兴趣轴上,
  // 故**临时**切到来源轴(不落盘,收藏照记住的);回到聚合(goContainerAll / goView)即读回记住的轴。
  const goSource = (sourceId) => {
    supersedePendingOpen();
    setDiscover(false);
    setActiveSourceId(sourceId);
    setActiveTagId(null); setActiveCustomInterestId(null);
    const nextMode = shapeOfSource(sourceId);
    setMode(nextMode);
    setScopeState({ ...readStoredScope(scopeUserRef.current, nextMode), axis: 'subscribed' });
  };
  // 单标签=兴趣轴的下钻(只在兴趣轴上可达)
  const goTag = (tagId) => {
    if (!interestAxisEnabled) return;
    supersedePendingOpen();
    setDiscover(false);
    setActiveSourceId(null);
    setActiveTagId(tagId);
    setActiveCustomInterestId(null);
    setScopeState((prev) => ({ ...prev, axis: 'interest' }));
  };
  const goInterest = (ref, article = null) => {
    const target = resolveInterestNavigation(ref);
    if (!target || !interestAxisEnabled || isGuest) return false;
    if (article) alignModeToArticle(article);
    else if (modeRef.current === 'social') { modeRef.current = 'article'; applyMode('article'); }
    supersedePendingOpen(); setDiscover(false);
    setActiveSourceId(null); setSearchInput(''); setSearchOpen(false);
    setActiveTagId(target.kind === 'tag' ? target.id : null);
    setActiveCustomInterestId(target.kind === 'custom' ? target.id : null);
    setScopeState({ axis: 'interest', favorite: false });
    return true;
  };
  // 站内分享深链:分享出来的 #/reader/a/{id},进来直接开这篇。
  // 等 sources 到位再执行——要靠 shapeOfSource 把容器切到这篇所属的宇宙(文章/动态/社交),
  // 否则会出现「在动态容器里显示一篇文章」的错位。取不到(已删/无权限)就静默留在默认视图,
  // 不弹错——收到链接的人对这篇失效与否无能为力,报错只是噪声。
  // ⚠️ deps 只留真正的触发条件,回调经 ref 取最新:selectArticle/shapeOfSource 会随无关
  // 状态(未读轮询等)重建,若列入 deps,fetch 在途中的任何一次重建都会 cleanup 掉本次
  // 落地(done 已置真不再重试)——表现为深链时灵时不灵的竞态。
  const deepLinkDoneRef = useRef('');
  const deepLinkCtxRef = useRef(null);
  useEffect(() => {   // 每轮渲染后同步最新回调(声明在深链 effect 之前,同轮先执行)
    deepLinkCtxRef.current = { shapeOfSource, selectArticle, onDeepLinkConsumed, subscribedIds };
  });
  // 「按 id 打开一篇」的可复用落地(深链初始播种与 AI 问答引用跳转共用同一路):
  // 切作用域+选中该篇一次完成,deepLinkKeepRef 通知清场 effect 保留右栏。
  // silent=true(深链)取不到时静默——收到链接的人对失效无能为力,报错只是噪声;
  // 默认(引用跳转)取不到时 Toast 说明,因为点击者正在等待跳转发生。
  // 后发为准(codex 检视 P2):慢网下连点两张早报卡,先发的请求后到不得覆盖后点的那篇;
  // 过时结果不导航、返回 null(与「不在库」的 false 区分,调用方据此决定是否退到原链)。
  // openSeqRef 声明在 selectArticle 之前,直接导航同样推进它。
  const openArticleById = useCallback(async (articleId, { silent = false } = {}) => {
    if (!articleId) return false;
    const seq = ++openSeqRef.current;
    loadReaderMarkdownView().catch(() => {});
    try {
      const article = await fetchArticleShared(articleId);
      if (seq !== openSeqRef.current) return null;
      if (!article?.id) throw new Error('empty');
      const ctx = deepLinkCtxRef.current;
      onBeforeOpenArticle?.();
      deepLinkKeepRef.current = true; // 通知作用域清场 effect:这次切换保留右栏(见 useLayoutEffect)
      setDiscover(false);
      setActiveSourceId(article.source_id || null);
      setActiveTagId(null); setActiveCustomInterestId(null);
      setGuideChoice({ key: '', value: '' });
      setKindChoice(EMPTY_KIND_CHOICE); // 导航到具体一篇:退出类型筛选,作用域 key 不变时也不留旧筛选
      const nextMode = ctx.shapeOfSource(article.source_id);
      setMode(nextMode);
      // 按 id 打开 = 导航到一篇具体文章:临时进入来源轴且放开收藏(否则该源列表可能不含这篇);
      // 不落盘,回聚合即恢复
      setScopeState({ axis: 'subscribed', favorite: false });
      ctx.selectArticle(article, { freshDetail: true });
      return true;
    } catch {
      if (seq !== openSeqRef.current) return null;
      if (!silent) showToast('这条内容已不在库中', 'error');
      return false;
    }
  }, [onBeforeOpenArticle, showToast, setKindChoice, fetchArticleShared]);
  // doneRef 存「已启动消费的 id」而非布尔:同一 id 在消费在途时 deps 重建重跑 effect
  // 不会双跳;消费完成后 App 清空 initialArticleId,这里同步清 doneRef——运行时深链
  // (粘进已开 tab,经 App 的 onPop 再次设值,含同一篇重复粘贴)才能再次落地。
  useEffect(() => {
    if (!initialArticleId) { deepLinkDoneRef.current = ''; return; }
    if (deepLinkDoneRef.current === initialArticleId || sourcesLoading) return;
    deepLinkDoneRef.current = initialArticleId;
    openArticleById(initialArticleId, { silent: true })
      .finally(() => { deepLinkCtxRef.current?.onDeepLinkConsumed?.(); });
  }, [initialArticleId, sourcesLoading, openArticleById]);

  // 收藏入口(源栏,与「全部XX」并列):看本容器全部收藏(容器级、不逐源)。
  // Folo 语义——收藏是与「全部」并列的一级过滤,不再挂在列头逐源。
  // 只撤来源 / 兴趣下钻、读回记住的轴(不动发现页与在途的按 id 打开;换版式进手机时 ReaderWorkspace 直接用它)
  const dropNarrowing = () => {
    setActiveSourceId(null); setActiveTagId(null); setActiveCustomInterestId(null);
    setScopeState(readStoredScope(scopeUserRef.current, modeRef.current)); // 离开下钻:恢复记住的轴
  };
  const goContainerAll = () => {
    supersedePendingOpen(); setDiscover(false); dropNarrowing();
  };
  // 正文那篇与主列表容器不一致时,主列表切到它的容器(codex 检视第 1 轮 P1-2):手机推入页里读的一篇,形态可能与内容 Tab
  // 当前视图不同——从正文发起标签检索要落在它所属的容器;跨到桌面版式时阅读窗按主列表容器画(播客 / 文章,社交不开阅读窗)。
  // keepArticle:经 deepLinkKeepRef 让这次换作用域保留右栏;modeRef 当场写,同一事件里随后的 goContainerAll 读到的是新容器
  const alignModeToArticle = (article, { keepArticle = false } = {}) => {
    const next = article?.source_id ? shapeOfSource(article.source_id) : null;
    if (!next || next === modeRef.current) return;
    if (keepArticle) deepLinkKeepRef.current = true;
    modeRef.current = next;
    applyMode(next);
  };
  // 栏头切轴:清掉两根轴的下钻项、落盘;点已点亮的段 = 回该轴全集(与点容器钮回聚合同义)。
  const setAxis = (axis) => {
    if (axis === 'interest' && !interestAxisEnabled) return;
    if (axis === 'interest' && guestBlocked('interest')) return;
    supersedePendingOpen();
    setDiscover(false);
    setActiveSourceId(null);
    setActiveTagId(null); setActiveCustomInterestId(null);
    const next = { ...scope, axis };
    writeStoredScope(scopeUserRef.current, modeRef.current, next);
    setScopeState(next);
  };
  // 列头收藏星:翻转并落盘;与轴 / 下钻项正交,不动它们
  const toggleFavoriteScope = () => {
    if (!scope.favorite && guestBlocked('favlist')) return;
    supersedePendingOpen();
    const next = { ...scope, favorite: !scope.favorite };
    writeStoredScope(scopeUserRef.current, modeRef.current, next);
    setScopeState(next);
  };
  // 搜索开关(条目列头就地展开):关闭即清词与标签过滤,列表回到无过滤。
  const toggleSearch = () => {
    if (searchOpen) {
      setSearchInput('');
      setGuideChoice({ key: '', value: '' });
    }
    setSearchOpen(!searchOpen);
  };
  // 视图轨激活态 = 发现页 或 当前容器(源内保持点亮——层级关系,不再互斥)
  const railActive = discover ? 'discover' : mode;

  // 列头回显(模型的安全网):标题 = 订阅 / 源名 / 兴趣 / 标签名;
  // 副文案 = 兴趣轴的「全站」+ 收藏星开着时的「收藏」。
  const interestAxis = scope.axis === 'interest';
  const listTitle = activeSourceId
    ? (sourceNameMap[activeSourceId] || activeSourceId)
    : activeCustomInterestId
      ? (customInterestUnavailable ? '兴趣暂不可用' : activeCustomInterest.name)
    : activeTagId
      ? (tagNameMap[activeTagId] || '兴趣')
      : (interestAxis ? '兴趣' : '订阅');
  const listSubtitle = [
    interestAxis && !activeTagId && !activeCustomInterestId && '全站',
    scope.favorite && '收藏',
  ].filter(Boolean).join(' · ');
  // 条目的「未订阅」标记只在兴趣轴(全站范围)有意义;单源预览由订阅横幅承担
  const showUnsubscribedMark = interestAxis && !activeSourceId;
  // 命中胶囊是透镜:全集与单源里照挂;单标签视图不挂(每行都因同一个标签而在,再挂是重复信息)
  const showInterestHit = !activeTagId;
  const activeTagName = activeTagId ? (tagNameMap[activeTagId] || '') : '';

  // ── 翻页(上一篇/下一篇):沿当前列表序 ──
  const activeIndex = useMemo(
    () => (activeArticle ? articles.findIndex((a) => a.id === activeArticle.id) : -1),
    [articles, activeArticle],
  );
  const prevArticle = activeIndex > 0 ? articles[activeIndex - 1] : null;
  const nextArticle = activeIndex >= 0 && activeIndex < articles.length - 1 ? articles[activeIndex + 1] : null;

  // ── 阅读窗 crumb ──
  const crumbSource = activeArticle ? sourceMap[activeArticle.source_id] : null;
  // 阅读窗已用 reader-pane-title 画了标题,正文首行若是同名标题(哆啦美日报的
  // 「# 🤖 哆啦美 AI 资讯日报 · 日期」是典型)就会连看两遍——渲染侧剥离。
  // 只动阅读窗:归档正文原样保留,导出/同步的独立 markdown 首行标题仍是正确的。
  const displayBody = useMemo(
    () => stripDuplicateLeadingHeading(activeBody, activeArticle?.title),
    [activeBody, activeArticle?.title],
  );
  // 译文首行若是标题(原文或译名)同样剥离
  const displayTranslatedBody = useMemo(
    () => stripDuplicateLeadingHeading(
      stripDuplicateLeadingHeading(translatedBody, activeArticle?.title),
      translatedTitle,
    ),
    [translatedBody, activeArticle?.title, translatedTitle],
  );
  // 中文源判定(v3.45):标题+正文开头以中文为主 → 不画「译为中文」二段(正文未到位时只看标题)
  const activeIsChinese = useMemo(
    () => looksChinese(`${activeArticle?.title || ''}\n${activeBody || ''}`),
    [activeArticle?.title, activeBody],
  );

  // 样页 meta:约 N 字 · 阅读 X 分钟(正文到位后计算;中文阅读速率取 ~400 字/分)
  const bodyStats = useMemo(() => {
    if (!activeBody) return null;
    const chars = activeBody.replace(/\s/g, '').length;
    if (chars < 100) return null;
    return { chars, minutes: Math.max(1, Math.round(chars / 400)) };
  }, [activeBody]);

  // 三谓词面板下列表统一按到货序(收藏不再按收藏时间另排),日期分组恒开
  const grouping = true;

  // 预览中的未订阅源(发现页「预览」跳入,Folo 语义):源栏顶浮现锚点行,
  // 条目列头下给显眼「＋ 订阅」横幅;订阅成功后两者自然消失、源落入所属分组。
  const activeUnsubscribed = activeSourceId && !subscribedIds.has(activeSourceId)
    ? (sourceMap[activeSourceId] || { source_id: activeSourceId, name: activeSourceId })
    : null;

  // 设置柜 OPML 确认导入发生在阅读器之外,写完后刷新源栏与未读。
  const opmlRefreshRef = useRef(() => {});
  useEffect(() => {
    opmlRefreshRef.current = () => {
      loadSources();
      loadUnreadCounts();
      refreshAggregateIfActive();
    };
  });
  useEffect(() => {
    const onChanged = () => opmlRefreshRef.current();
    window.addEventListener('dorami-subscriptions-changed', onChanged);
    return () => window.removeEventListener('dorami-subscriptions-changed', onChanged);
  }, []);

  return {
    isGuest,
    // 源目录 / 订阅
    sources, subscribedIds, sourcesLoading, discoverSources, subscribedSources,
    sourceMap, sourceNameMap, shapeOfSource, sidebarGroups, hasNoSubscriptions,
    socialSources, platformCount, pinningId,
    handleSubscribe, handleUnsubscribe, handleToggleSourceHidden,
    // 用户自定源
    handleAddCustomSource, handleRemoveCustomSource,
    // 源合集
    collections, discoverCollectionId, setDiscoverCollectionId,
    collectionPinningId, handleSubscribeCollection, handleUnsubscribeCollection,
    shapePinning, handleSubscribeShape,
    // 视图 / 导航
    mode, activeSourceId, favOnly, discover, openDiscover, closeDiscover, discoverShape, setDiscoverShape,
    socialView, podcastView, railActive, listTitle, listSubtitle,
    goView, goSource, goTag, goInterest, resolveInterestNavigation, goContainerAll, dropNarrowing, alignModeToArticle,
    // 内容类型筛选(issue #178)
    kindFilter, setKindFilter, kindFacetItems, podcastGuideFilter, setPodcastGuideFilter,
    // 左栏一根轴(issue #27 五稿)
    listWindowRevision: listWindow.windowRevision, interestListUnavailable, pageFailed, retryInterestList,
    activeCustomInterestId, customInterestUnavailable, customInterests, interestCapabilities, interestRevision, sessionKey, canMarkAllRead,
    scope, setAxis, toggleFavoriteScope, activeTagId, activeTagName, interestGroups, hasInterests, refreshInterests,
    interestAxisEnabled, showUnsubscribedMark, showInterestHit,
    activeSourceHidden, activeUnsubscribed, grouping,
    // 搜索
    searchOpen, searchInput, setSearchInput, searchQuery, toggleSearch, searchForTag,
    // 未读体系
    unreadBySource, unreadOnly, setUnreadOnly, scopeUnread, unreadByShape,
    isArticleUnread, toggleArticleRead, handleTogglePaneRead, handleToggleSocialRead,
    handleMarkAllRead, markSourceAllRead, markingRead, paneReadToggling, socialReadToggling,
    freshCount, handleRefreshFresh,
    // 列表
    articles, articlesTotal, articlesLoading, loadingMore, hasMore, handleLoadMore,
    listRef, sentinelRef,
    // 其它列表实例(手机推入页):登记处 + 按实例范围全部标读
    listRegistry, markListAllRead,
    // 选中文章 / 正文
    activeArticle, activeBody, activeBodyLoading, selectArticle, openArticleById, refreshActiveArticle, supersedePendingOpen,
    schedulePrefetch, cancelPrefetch,
    activeIndex, prevArticle, nextArticle,
    crumbSource, displayBody, displayTranslatedBody, bodyStats,
    // 收藏
    favoriteIds, favTogglingId, handleToggleFavorite,
    // 分享
    shareOpen, setShareOpen,
    // AI(翻译 / 速读)
    showTranslation, translating, hasTranslation, translationReady, translatedBody, translatedTitle,
    translation, activeIsChinese, handleTranslate, resumeTranslation, restartTranslation,
    activeSummary, summarizing, handleSummarize,
    socialTranslations, toggleSocialTranslation,
    // 上下文菜单 items(桌面右键 / 移动长按共用)
    isAdminSession, buildArticleMenuItems, buildSourceMenuItems, buildSocialMenuItems,
  };
}
