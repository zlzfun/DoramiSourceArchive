import { Component, useCallback, useState, useEffect, useMemo, useRef, lazy, Suspense } from 'react';
import {
  BookOpen,
  Bot,
  CloudDownload,
  Database,
  History,
  Loader2,
  LogOut,
  Moon,
  Newspaper,
  Settings,
  ShieldCheck,
  Sun,
} from 'lucide-react';
import Toast from './components/Toast';
import LoginScreen from './components/LoginScreen';
import LoginPrompt from './components/LoginPrompt';
import LayerPage from './components/layer/LayerPage';
import BrandLogoImage from './components/BrandLogoImage';
import RailLogoutAvatar from './components/RailLogoutAvatar';
import TabErrorBoundary from './components/TabErrorBoundary';
import AiGradientDefs from './components/AiGradientDefs';
import { useTheme } from './theme';
import { avatarInitial, avatarHue } from './utils/avatarColor';
import { authGeneration, bumpAuthGeneration, fetchAuthSession, fetchFeedbackUnreadCount, fetchFetchers, fetchRuntimeInfo, loginAdmin, logoutAdmin, setSupportedMediaVariants, startGuestSession } from './api';
import RunningWidget from './components/RunningWidget';
import { useRunningProgress } from './hooks/useRunningProgress';
import { usePolling } from './hooks/usePolling';
import { useCompactLayout } from './hooks/useCompactLayout';
import { deepLinkArticleId } from './utils/shareLink';
import { formatOpsPath, parseOpsPath } from './utils/opsNav';
import { clearPlayerSession } from './utils/playerCore';
import { LOGIN_REQUIRED_EVENT } from './utils/loginPrompt';
import { authQueue, decideAuthExpired } from './utils/authSession';
import { TitlePreferenceContext, useTitlePreferenceState } from './hooks/useTitlePreference';
import { createDualLazyLoader } from './utils/readerTrimHelpers';

// Tab 组件按路由惰性加载：各自独立 chunk，登录页与读者态不再下载用不到的重依赖
// （AdminOpsTab→recharts、ReaderTab→react-markdown）。每个 Tab 挂在独立
// Suspense 边界内，故加载新 Tab 不会波及已挂载 Tab（避免切换时整屏闪 fallback）。
const DataTab = lazy(() => import('./components/DataTab'));
const FetchTab = lazy(() => import('./components/FetchTab'));
const FetchRunsTab = lazy(() => import('./components/FetchRunsTab'));
const GenerationFlowsTab = lazy(() => import('./components/GenerationFlowsTab'));
const AdminOpsTab = lazy(() => import('./components/AdminOpsTab'));
const TaxonomyReviewPanel = lazy(() => import('./components/admin/TaxonomyReviewPanel'));
const ReaderWorkspace = lazy(() => import('./components/ReaderWorkspace'));

// 设置面板按需加载(issue #358 Wave P1):未打开设置的会话零下载十个设置分区模块;
// 失败记录在单次抛给 SettingsErrorBoundary 后清空,既避免 Suspense 死循环、又允许网络恢复后再次点开重试而不拖垮主界面(Codex P1-2)。
const settingsLoader = createDualLazyLoader({
  desktop: () => import('./components/SettingsModal'),
  mobile: () => import('./components/mobile/MobileSettings'),
});

function LazySettingsHost({ isMobile, ...props }) {
  const key = isMobile ? 'mobile' : 'desktop';
  const err = settingsLoader.readError(key);
  if (err) throw err;
  const Panel = settingsLoader.cache[key];
  if (!Panel) throw settingsLoader.load(isMobile);
  return <Panel {...props} />;
}

class SettingsErrorBoundary extends Component {
  state = { hasError: false };

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch(error) {
    this.props.onLoadError?.(error);
  }

  componentDidUpdate(prevProps) {
    if (this.state.hasError && !prevProps.open && this.props.open) {
      this.setState({ hasError: false });
    }
  }

  render() {
    if (this.state.hasError) return null;
    return this.props.children;
  }
}

// Tab chunk 加载期的占位（与顶层 checking-state 同语汇，克制不喧宾夺主）。
function TabFallback() {
  return (
    <div className="flex min-h-[40vh] items-center justify-center">
      <Loader2 className="h-5 w-5 animate-spin text-slate-500" />
    </div>
  );
}

// 每个 Tab 独立的 错误边界 × Suspense 组合:chunk 拉取失败或子树渲染抛错只降级本页,
// 不再整站白屏(此前无任何 ErrorBoundary,lazy chunk 失败会击穿到根)。
function TabBoundary({ children }) {
  return (
    <TabErrorBoundary>
      <Suspense fallback={<TabFallback />}>{children}</Suspense>
    </TabErrorBoundary>
  );
}

// ── 导航 / 历史锚点 ──
// 把「标签 + 子视图」镜像到 URL hash（#/runs/history），跨页跳转的聚焦上下文存在 history.state 里。
// 让浏览器「返回」能逐级退回：子视图切换 → 标签切换 → 跨页跳转的原位。
const ALL_TABS = ['reader', 'data', 'fetch', 'runs', 'brief', 'admin'];

const FEEDBACK_UNREAD_POLL_MS = 5 * 60 * 1000; // 反馈回复角标轮询:回复非即时通讯,低频足够
// runs 的双视图已随运行波(调度台)退役:旧书签 #/runs/history、#/runs/jobs 在
// hashToRoute 里因 runs 不再是 SUBVIEW 而自然归一到 #/runs,无需特判。
// 运维管理(issue #114)的子视图 = 页 / 板块路径(`#/admin/<页>/<板块>`),空串 = 首页;解析与校验在 utils/opsNav。
const TAB_DEFAULT_VIEW = { fetch: 'catalog', admin: '' };
const SUBVIEW_TABS = new Set(['fetch', 'admin']);

// 运行能力的非乐观初始/重置值：能力未知（未登录 / 登出 / 会话过期）时按「都未启用」，
// 避免在 fetchRuntimeInfo 返回前把 collector 界面闪给读者。初始化与两处重置共用同一形状，
// 防字段遗漏（如 ai_beta_enabled/llm_configured 曾在重置时丢失）。
const INITIAL_RUNTIME = {
  role: 'all',
  collector_enabled: false,
  reader_enabled: false,
  ai_beta_enabled: false,
  llm_configured: false,
  personal_digest_enabled: false,
  // 读者点播能力位(issue #137):总闸 ∧ 本部署真能跑;未知时按不可用,宁可晚一拍画入口。
  ondemand: { podcast: false, article: false },
  media_variants: [],
  default_surface: 'console',
};

// 管理员双界面(v3.19 多管理员波):surfaceMode 存 sessionStorage——刷新不丢、关标签页归零,
// 符合「隐藏切换」低调气质;登出/会话过期时清除。
const SURFACE_KEY = 'dorami-surface';

function readStoredSurface() {
  try { return sessionStorage.getItem(SURFACE_KEY); } catch { return null; }
}

function writeStoredSurface(value) {
  try {
    if (value) sessionStorage.setItem(SURFACE_KEY, value);
    else sessionStorage.removeItem(SURFACE_KEY);
  } catch { /* 沙箱环境禁用 storage,忽略 */ }
}

function defaultViews() {
  return { fetch: 'catalog', admin: '' };
}

function routeToHash(tab, views) {
  if (SUBVIEW_TABS.has(tab) && views[tab]) return `#/${tab}/${views[tab]}`;
  return `#/${tab}`;
}

function hashToRoute(hash) {
  const parts = String(hash || '').replace(/^#\/?/, '').split('/').filter(Boolean);
  // 历史书签兼容:AI 日报页签曾长期沿用「接入集成」纪元的 id 'mcp'(#/mcp),现已与 MCP 无关。
  if (parts[0] === 'mcp') parts[0] = 'brief';
  const tab = ALL_TABS.includes(parts[0]) ? parts[0] : 'data';
  let view = SUBVIEW_TABS.has(tab) ? (parts[1] || TAB_DEFAULT_VIEW[tab]) : null;
  // 运维页的视图是两段路径(页 / 板块);未知页归一到首页,未知板块只留页。
  if (tab === 'admin') view = formatOpsPath(parseOpsPath(parts.slice(1).join('/')));
  // 已下线的子视图归一到默认视图，兼容陈旧书签：#/fetch/groups（「采集范围」，实体简化阶段 1 移除）。
  if (tab === 'fetch' && view === 'groups') view = TAB_DEFAULT_VIEW.fetch;
  return { tab, view };
}

function navFromHash() {
  const r = typeof window !== 'undefined' && window.location.hash ? hashToRoute(window.location.hash) : { tab: 'data', view: null };
  const views = defaultViews();
  if (SUBVIEW_TABS.has(r.tab)) views[r.tab] = r.view || TAB_DEFAULT_VIEW[r.tab];
  return { tab: r.tab, views, focus: null };
}

function BrandLogo({ logoError, onLogoError, rail = false }) {
  // rail 变体:32px 品牌位,与阅读器视图轨同规格(导轨风格向视图轨靠拢)
  if (rail) {
    return !logoError ? (
      <BrandLogoImage
        displaySize={32}
        alt="哆啦美"
        className="reader-vrail-brand-img"
        onError={onLogoError}
      />
    ) : (
      <div className="reader-vrail-brand" aria-hidden="true">
        <Bot />
      </div>
    );
  }
  return !logoError ? (
    <BrandLogoImage
      displaySize={48}
      alt="哆啦美"
      className="h-12 w-12 rounded-[var(--r-card)] object-contain shadow-sm"
      onError={onLogoError}
    />
  ) : (
    <div className="brand-mark flex h-12 w-12 items-center justify-center rounded-[var(--r-card)]">
      <Bot className="h-6 w-6 text-white" />
    </div>
  );
}

export default function App() {
  const reviewPath = typeof window !== 'undefined' ? window.location.pathname.match(/^\/review\/taxonomy(?:\/(\d+))?\/?$/) : null;
  // 断点变化只换阅读器视图，共同父组件持续持有阅读状态。
  const isMobile = useCompactLayout();
  const [nav, setNav] = useState(navFromHash);
  const navRef = useRef(nav);
  const activeTab = nav.tab;
  const { theme, setTheme, toggleTheme, effective } = useTheme();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsEverOpened, setSettingsEverOpened] = useState(false);
  if (settingsOpen && !settingsEverOpened) setSettingsEverOpened(true);
  // 设置柜深链:读者头像菜单「接入集成」直落聚合接口分区;常规入口落账户区。
  const [settingsSection, setSettingsSection] = useState('account');
  // 手机设置页的资料卡读数(issue #230:「我的」并进设置页,订阅数由阅读器在点头像时带过来)
  const [settingsMeta, setSettingsMeta] = useState(null);
  const openSettings = useCallback((section = 'account', meta = null) => {
    settingsLoader.clearAllFailures();
    setSettingsSection(section);
    setSettingsMeta(meta);
    setSettingsOpen(true);
  }, []);
  const [mountedTabs, setMountedTabs] = useState(() => {
    const base = new Set([isMobile ? 'reader' : nav.tab]);
    // 刷新恢复(v3.19 双界面):admin 上次停留在阅读器界面时,surfaceMode 由 sessionStorage
    // 恢复为 'reader',但 reader 面板只靠 enterReader() 挂载——刷新不经它,导致
    // readerView 下管理页签全部 is-off 而 reader 未挂载,整页空白。首帧即补挂载。
    if (isMobile || readStoredSurface() === 'reader') base.add('reader');
    return base;
  });
  useEffect(() => {
    const tab = isMobile ? 'reader' : nav.tab;
    setMountedTabs((current) => current.has(tab) ? current : new Set(current).add(tab));
  }, [isMobile, nav.tab]);
  const [toast, setToast] = useState({ show: false, message: '', type: 'info' });
  const [logoError, setLogoError] = useState(false);
  const [availableFetchers, setAvailableFetchers] = useState([]);
  const [runtimeInfo, setRuntimeInfo] = useState(INITIAL_RUNTIME);
  const [runtimeLoaded, setRuntimeLoaded] = useState(false);
  const [runtimeGen, setRuntimeGen] = useState(-1);
  const [authState, setAuthState] = useState({ status: 'checking', user: null });
  // ── 游客(issue #213)──
  // guestAccessEnabled:匿名会话载荷 / runtime 的总闸位,登录页据此显示「游客登录」。
  // guestLogin:游客点了「登录」——登录页叠在阅读器之上(不卸载阅读器,「返回继续逛逛」原样回来);
  // returnArticleId 是登录后要回到的那篇(取打开登录页那一刻「眼前正在看的那篇」,见 visibleArticleRef)。
  // 游客登录成账号时主界面先卸载、新 runtime 到达后重新挂载(检视 F2),回跳只由新身份的阅读器消费;
  // readerEpoch 只在游客会话静默续期时手动 +1。
  const [guestAccessEnabled, setGuestAccessEnabled] = useState(false);
  const [guestLogin, setGuestLogin] = useState(null);
  const [loginPrompt, setLoginPrompt] = useState({ open: false, request: null });
  const [readerEpoch, setReaderEpoch] = useState(0);
  const [guestEntryHint, setGuestEntryHint] = useState(false);
  const lastLoginPromptAtRef = useRef(0);
  const guestResumeAtRef = useRef(0);
  // 眼前正在看的那篇(检视 F3):由阅读器外壳上报——桌面阅读窗可见、移动正文页打开时才有,否则 null
  const visibleArticleRef = useRef(null);
  const handleVisibleArticleChange = useCallback((articleId) => { visibleArticleRef.current = articleId || null; }, []);
  const [articlesDirty, setArticlesDirty] = useState(false);
  const [runsDirty, setRunsDirty] = useState(false);
  // 跨页跳转的聚焦上下文：单一通道 { tab, payload }。目标 Tab 自行解释 payload，
  // 消费后调 clearPendingFocus 归零。取代原先每种跳转一套 state + clear 回调 + applyFocus 分支。
  const [pendingFocus, setPendingFocus] = useState(null);
  const clearPendingFocus = useCallback(() => setPendingFocus(null), []);
  // 「保存为采集任务」的一次性 handoff：节点管理发起 → 切到任务与运行 → 预填新建编辑器后回执清空。
  // 独立于 pendingFocus 通道，避免与运行历史的 pendingFilter（同走 tab==='runs'）相撞。
  const [pendingJobDraft, setPendingJobDraft] = useState(null);
  const clearPendingJobDraft = useCallback(() => setPendingJobDraft(null), []);

  // ── 角色 × 界面模式(v3.19 多管理员波)──
  // isReaderRole:账号角色语义(tabs 过滤/重定向/文案);admin 也是读者:经轨底隐藏切换钮
  // 进入阅读器 standalone 形态。surfaceMode('console'|'reader')只对 admin 有意义,
  // 不动 tabs/activeTab/hash——退出即回原页签。
  // 游客(issue #213):读者面的只读角色——布局同读者;需要账号的操作走登录提示(utils/loginPrompt)。
  // runtime 未到时先按会话载荷判,避免游客首帧闪成读者文案。
  const isGuest = runtimeInfo.account_role === 'guest' || authState.user?.role === 'guest';
  const isReaderRole = runtimeInfo.account_role === 'user' || isGuest;
  const isAdminRole = runtimeInfo.account_role === 'admin';
  const isGuestRef = useRef(false);
  useEffect(() => { isGuestRef.current = isGuest; }, [isGuest]);
  useEffect(() => {
    if (typeof runtimeInfo.guest_access_enabled === 'boolean') setGuestAccessEnabled(runtimeInfo.guest_access_enabled);
  }, [runtimeInfo.guest_access_enabled]);
  const [surfaceMode, setSurfaceMode] = useState(readStoredSurface);

  // ── 反馈未读回复角标(读者账号;反馈是「读者→管理员」通道,admin 无此入口)──
  // 低频轮询计数;打开设置柜反馈分区即 mark-seen 清零(SettingsModal 回调)。
  const [feedbackUnread, setFeedbackUnread] = useState(0);
  const feedbackBadgeEnabled = runtimeInfo.account_role === 'user' && authState.status === 'authenticated';
  const pollFeedbackUnread = useCallback(async () => {
    const data = await fetchFeedbackUnreadCount();
    setFeedbackUnread(data?.unread ?? 0);
  }, []);
  usePolling(pollFeedbackUnread, FEEDBACK_UNREAD_POLL_MS, { enabled: feedbackBadgeEnabled });
  const handleFeedbackSeen = useCallback(() => setFeedbackUnread(0), []);

  const enterReader = useCallback(() => {
    setMountedTabs(prev => (prev.has('reader') ? prev : new Set(prev).add('reader')));
    setSurfaceMode('reader');
    writeStoredSurface('reader');
  }, []);
  const exitReader = useCallback(() => {
    setSurfaceMode('console');
    writeStoredSurface('console');
  }, []);

  // 文章深链(#/reader/a/{id},同事分享的站内链接):在导航体系 replace 掉 hash 之前
  // 就地取走文章 id——commitNav 的初始播种会把 hash 改写成 #/{tab},晚一步就读不到了。
  // 消费后清空 deepLinkArticle,避免同一会话里返回阅读器时反复跳回这篇;
  // hadDeepLink 不清,专供下面的界面决策——子组件的 effect 先于父组件跑,
  // 若两者共用一个会被清空的值,消费与界面切换会形成时序竞态。
  const [deepLinkArticle, setDeepLinkArticle] = useState(
    () => (typeof window !== 'undefined' ? deepLinkArticleId(window.location.hash) : ''),
  );
  const [hadDeepLink] = useState(() => Boolean(deepLinkArticle));
  const clearDeepLink = useCallback(() => setDeepLinkArticle(''), []);

  // 登录门阶段的运行时深链:停在登录页的 tab 被同源 hash 导航带入深链(IM/微信内嵌
  // webview 复用已开 tab、或往地址栏粘链接)时不 remount,mount 的一次性取值接不住,
  // 而 authenticated 后才注册的 popstate 监听此刻尚不存在——登录后 commitNav 重播
  // 会把 hash 覆写成 #/{tab},id 就永久丢了。这里补一个登录门专属的 hashchange 承接:
  // 见深链即取值存入 state,登录后由既有链路(admin 界面切换 + initialArticleId 消费)接管。
  // 与 onPop 不同,这里非深链 hash 会清空 pending——登录前不存在「在途消费」,
  // 捕获深链后用户又退回普通页再登录时,不该把陈旧的那篇开出来(codex 检视抓出)。
  useEffect(() => {
    if (authState.status === 'authenticated') return undefined;
    const onHash = () => setDeepLinkArticle(deepLinkArticleId(window.location.hash));
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, [authState.status]);

  // 带文章深链进来的 admin 一律落到阅读器:深链的意图明确到具体一篇,压过
  // 默认落地偏好、也压过本 tab 会话里「上次停在管理台」的记忆——否则同事发来的
  // 链接会开在看不见的隐藏阅读器里,用户只看到管理台,以为链接坏了。
  // deepLinkArticle 也在条件里:运行时深链(把链接粘进已开着的 tab,见 onPop)同样
  // 要把停在管理台的 admin 切过去;消费后清空重跑时二者皆空,原样返回。
  useEffect(() => {
    if (!runtimeLoaded || !isAdminRole || (!hadDeepLink && !deepLinkArticle)) return;
    enterReader();
  }, [runtimeLoaded, isAdminRole, hadDeepLink, deepLinkArticle, enterReader]);

  // 登录默认落地界面:本会话尚无切换记录(sessionStorage 空)时,按账户偏好落地。
  // deepLinkArticle 也在判定里:登录门 hashchange 承接的深链不更新 hadDeepLink,
  // 而本 effect 与上面的深链 enterReader effect 同一 commit 内先后执行、读的是
  // 同轮闭包里的 surfaceMode===null——若只看 hadDeepLink,default_surface=console
  // 会把刚设的 'reader' 覆写回 'console',文章在隐藏阅读器里被消费(codex 检视抓出)。
  useEffect(() => {
    if (!runtimeLoaded || !isAdminRole || surfaceMode !== null) return;
    if (hadDeepLink || deepLinkArticle || runtimeInfo.default_surface === 'reader') enterReader();
    else setSurfaceMode('console');
  }, [runtimeLoaded, isAdminRole, surfaceMode, runtimeInfo.default_surface, enterReader, hadDeepLink, deepLinkArticle]);

  // history.state 回放时重新点燃这一次性聚焦，让目标页重新定位/筛选。
  const applyFocus = useCallback((focus) => {
    setPendingFocus(focus || null);
  }, []);

  // 写入历史 + 应用路由的单一出口；replace 用于初始播种和角色重定向（不留多余历史条目）。
  const commitNav = useCallback((next, { replace = false } = {}) => {
    const url = routeToHash(next.tab, next.views);
    const histState = { tab: next.tab, views: next.views, focus: next.focus || null };
    try {
      if (replace) window.history.replaceState(histState, '', url);
      else window.history.pushState(histState, '', url);
    } catch { /* 某些沙箱环境禁用 history，忽略即可 */ }
    navRef.current = next;
    setNav(next);
    if (!isMobile) setMountedTabs(prev => (prev.has(next.tab) ? prev : new Set(prev).add(next.tab)));
    applyFocus(next.focus);
  }, [applyFocus, isMobile]);

  const goTab = useCallback((tab, options = {}) => {
    const cur = navRef.current;
    // 已在运维功能页时再点左轨「运维」= 回运维首页(issue #114:首页即目录)。
    if (cur.tab === 'admin' && tab === 'admin' && cur.views.admin && !options.replace) {
      commitNav({ tab, views: { ...cur.views, admin: '' }, focus: null });
      return;
    }
    if (cur.tab === tab && !options.replace) return; // 点击当前标签：不重复入栈
    commitNav({ tab, views: cur.views, focus: null }, options);
  }, [commitNav]);

  const goView = useCallback((tab, view) => {
    const cur = navRef.current;
    if (cur.tab === tab && cur.views[tab] === view) return; // 视图未变：no-op（拦掉子组件的冗余同步）
    commitNav({ tab, views: { ...cur.views, [tab]: view }, focus: null });
  }, [commitNav]);

  const jumpWithFocus = useCallback((tab, view, focus) => {
    const cur = navRef.current;
    const views = view ? { ...cur.views, [tab]: view } : cur.views;
    commitNav({ tab, views, focus });
  }, [commitNav]);

  const openAdminPodcastQuota = useCallback(() => {
    setSettingsOpen(false);
    // 视图写进地址(#/admin/podcast/asr);focus 让「已停在同一板块」时也重新落位高亮。
    jumpWithFocus('admin', 'podcast/asr', {
      tab: 'admin',
      payload: { page: 'podcast', block: 'asr' },
    });
  }, [jumpWithFocus]);

  // 设置柜「凭据 → 定时同步」回指(issue #261):数据同步区已迁到运维 · 节点同步,落到「连接与定时」板块
  const openAdminSyncLink = useCallback(() => {
    setSettingsOpen(false);
    jumpWithFocus('admin', 'sync/link', {
      tab: 'admin',
      payload: { page: 'sync', block: 'link' },
    });
  }, [jumpWithFocus]);

  // 设置柜「凭据 → X API」回指(issue #291):配额与本月开销在运维 · 存储与外部资源的「X API」板块
  const openAdminXQuota = useCallback(() => {
    setSettingsOpen(false);
    jumpWithFocus('admin', 'external/xapi', {
      tab: 'admin',
      payload: { page: 'external', block: 'xapi' },
    });
  }, [jumpWithFocus]);

  const setFetchView = useCallback((v) => goView('fetch', v), [goView]);
  const setAdminView = useCallback((v) => goView('admin', v), [goView]);

  const markArticlesDirty = useCallback(() => setArticlesDirty(true), []);
  const clearArticlesDirty = useCallback(() => setArticlesDirty(false), []);

  // 全局运行进度:跨页浮窗数据源。kick 通道复用 onRunsChanged(两页发起运行都会经过);
  // 节点页自身有行内进度+信号灯条,浮窗在该页隐藏(去重),其余页面获得跨页感知。
  const {
    progress: globalRunProgress,
    runningIds: globalRunningIds,
    kick: kickRunningProgress,
  } = useRunningProgress(authState.status === 'authenticated' && runtimeInfo.collector_enabled);

  const markRunsDirty = useCallback(() => { setRunsDirty(true); kickRunningProgress(); }, [kickRunningProgress]);
  const clearRunsDirty = useCallback(() => setRunsDirty(false), []);

  const viewArticlesForSource = useCallback((sourceId) => {
    jumpWithFocus('data', null, { tab: 'data', payload: { source_id: sourceId } });
  }, [jumpWithFocus]);

  const viewRunsForSource = useCallback((fetcherId, options = {}) => {
    jumpWithFocus('runs', null, { tab: 'runs', payload: { fetcher_id: fetcherId, status: options.status || '' } });
  }, [jumpWithFocus]);
  const viewRunningTasks = useCallback(() => {
    jumpWithFocus('runs', null, { tab: 'runs', payload: { fetcher_id: '', status: 'running' } });
  }, [jumpWithFocus]);

  // 节点管理「保存为采集任务」→ 切到任务与运行，本地打开新建编辑器（草稿）。
  const saveSelectionAsJob = useCallback((draft) => {
    setPendingJobDraft(draft);
    jumpWithFocus('runs', null, null);
  }, [jumpWithFocus]);

  // 知识台账「数据来源」列点击 → 定位并展开节点管理（采集端）里对应来源。
  const focusSourceNode = useCallback((sourceId) => {
    if (!sourceId) return;
    if (runtimeInfo.collector_enabled) {
      jumpWithFocus('fetch', 'catalog', { tab: 'fetch', payload: { source_id: sourceId } });
    }
  }, [runtimeInfo.collector_enabled, jumpWithFocus]);

  // 历史锚点：初始播种 + 监听浏览器返回/前进。
  // 只在已登录后接管 URL——登录门前播种会把文章深链(#/reader/a/{id})提前改写成
  // #/reader,而深链 id 只存在 React state 里:登录页阶段任何一次页面重载(切去
  // IM/密码管理器后 webview 被回收重建、手动刷新)都会让深链永久丢失,登录后落首页。
  // 推迟到 authenticated 后,登录页期间 hash 保持原样,重载后重新 mount 仍取得到 id;
  // 登录门本身没有导航体系,不播种也无历史可锚。会话过期再登录时重播 replace 无损。
  useEffect(() => {
    if (authState.status !== 'authenticated') return undefined;
    commitNav(navRef.current, { replace: true });
    const onPop = (event) => {
      // 运行时深链:把 #/reader/a/{id} 粘进已开着的 tab(地址栏 hash 导航同样走
      // popstate,不 remount)——mount 时那次一次性取值接不住,这里补取。
      // 非深链 hash(常规返回/前进)不动 deepLinkArticle,避免误清在途消费。
      const deepId = deepLinkArticleId(window.location.hash);
      if (deepId) setDeepLinkArticle(deepId);
      let route = event.state && event.state.tab ? event.state : null;
      if (!route) {
        const h = hashToRoute(window.location.hash);
        const views = { ...navRef.current.views };
        // 运维首页的视图是空串,也要写回(否则从功能页地址栏退回 #/admin 会停在上一页)。
        if (SUBVIEW_TABS.has(h.tab)) views[h.tab] = h.view || TAB_DEFAULT_VIEW[h.tab];
        route = { tab: h.tab, views, focus: null };
      }
      // 深链取走后把这条历史的地址改回常规路由(issue #230 批 4a,批 3a 观察):否则读完「返回列表」(层的程序性回退)
      // 回到这条记录时地址仍是 #/reader/a/{id},又被当成新深链把正文重新打开。登录后首屏的深链由 commitNav 的 replace 播种同样改掉
      if (deepId) {
        try { window.history.replaceState({ tab: route.tab, views: route.views, focus: null }, '', routeToHash(route.tab, route.views)); } catch { /* 禁用 history 的沙箱:照旧 */ }
      }
      navRef.current = route;
      setNav(route);
      setMountedTabs(prev => (prev.has(route.tab) ? prev : new Set(prev).add(route.tab)));
      applyFocus(route.focus);
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authState.status]);

  const toastTimerRef = useRef(null);
  const hideToast = useCallback(() => {
    if (toastTimerRef.current) { clearTimeout(toastTimerRef.current); toastTimerRef.current = null; }
    // 仅翻转 show=false，保留 message/type 以便离场动画期间内容不闪空。
    setToast(t => ({ ...t, show: false }));
  }, []);
  const showToast = useCallback((message, type = 'info', options = {}) => {
    // 游客的账户写 / AI 额度被拦时已弹登录提示(issue #213),同一拍里调用方的报错 toast 不再重复。
    if (type === 'error' && Date.now() - lastLoginPromptAtRef.current < 1500) return;
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    setToast({
      show: true,
      message: typeof message === 'string' ? message : JSON.stringify(message),
      type,
      action: options.action || null,
    });
    // error 更可能需要阅读/复制，停留更久（6s）；info/success 维持 3s；带动作的提示给足 6s。
    const duration = options.duration || (type === 'error' || options.action ? 6000 : 3000);
    toastTimerRef.current = setTimeout(() => setToast(t => ({ ...t, show: false })), duration);
  }, []);

  // 防止「登录预热」与「authenticated 副作用」并发重复拉取
  const runtimeLoadingRef = useRef(false);

  // 只重取能力位并返回本次结果(v3.55 issue #31 检视返修):账户写操作可能改变根管理员判据
  // (回落根把 admin 升回管理员),运维台据返回值决定是否还该拉账户名单,不复用会顺带重取
  // 全部 fetchers 的 loadRuntimeAndFetchers。
  const refreshRuntime = useCallback(async () => {
    try {
      const gen = authGeneration();
      const runtime = await fetchRuntimeInfo();
      if (gen !== authGeneration()) return null; // 途中换了身份:旧身份的能力位作废
      setSupportedMediaVariants(runtime?.media_variants);
      setRuntimeInfo(runtime);
      setRuntimeGen(gen);
      return runtime;
    } catch {
      return null;
    }
  }, []);

  const loadRuntimeAndFetchers = useCallback(async (quiet = false) => {
    if (runtimeLoadingRef.current) return;
    runtimeLoadingRef.current = true;
    let attemptGen = authGeneration();
    try {
      // 拉取途中 Cookie 换过身份(续期与登录交错,检视 R2 观察项)就丢弃旧身份的能力位、按新身份重拉,
      // 免得晚到的旧 runtime 盖住新会话。代次只在认证队列里推进,换身份是有限次的,循环必然收敛。
      let runtime;
      let gen;
      for (;;) {
        gen = authGeneration();
        attemptGen = gen;
        runtime = await fetchRuntimeInfo();
        if (gen === authGeneration()) break;
      }
      setSupportedMediaVariants(runtime?.media_variants);
      setRuntimeInfo(runtime);
      setRuntimeGen(gen);
      // 能力位就绪即放行主界面渲染(issue #358 Wave P1):避免落读者面的 admin 多等一轮跨境 /api/fetchers RTT。
      setRuntimeLoaded(true);
      if (runtime.collector_enabled) {
        // 模板节点(is_template:generic_* 参数驱动通用抓取器)只在后端保留——
        // 作 source-configs/source_builder 执行底座与新节点开发模板;目录一律不显现
        // (新增源的正道 = 写代码固化质量有保障的 preset)。
        fetchFetchers()
          .then((fetchers) => {
            if (gen !== authGeneration()) return;
            setAvailableFetchers(fetchers.filter((f) => !f.is_template));
          })
          .catch((error) => {
            if (gen !== authGeneration()) return;
            if (!quiet) showToast(error.message || '网络连接异常，无法获取后端数据。', 'error');
          });
      } else {
        setAvailableFetchers([]);
      }
    } catch (error) {
      if (attemptGen === authGeneration()) setSupportedMediaVariants([]);
      if (!quiet) showToast(error.message || `网络连接异常，无法获取后端数据。`, 'error');
    } finally {
      // 能力已就绪（成功或失败都放行渲染，失败时退回非乐观默认）
      runtimeLoadingRef.current = false;
      setRuntimeLoaded(true);
    }
  }, [showToast]);

  useEffect(() => {
    const applyAnalysisConfig = (event) => {
      const enabled = event.detail?.personal_digest_enabled;
      if (typeof enabled === 'boolean') {
        setRuntimeInfo((current) => ({ ...current, personal_digest_enabled: enabled }));
      }
    };
    window.addEventListener('dorami-analysis-config-changed', applyAnalysisConfig);
    return () => window.removeEventListener('dorami-analysis-config-changed', applyAnalysisConfig);
  }, []);

  // 失败自愈(v3.32):runtime 拉取失败时能力位以全 false 落地(FAB/管理页签随之消失),
  // 而重拉闸门 runtimeLoaded 已置真、不会再试——dev 后端重启/热重载的窗口期一旦撞上,
  // 就会卡死在「什么都没启用」的假象里,看起来像"配置丢了"(DB 其实原样)。
  // 以 account_role 缺失或 runtimeGen 落后于当前 authGeneration(游客静默续期后新会话首次探测失败,Codex P2-2)为哨兵,安静地每 3s 重拉直到同步。
  useEffect(() => {
    if (authState.status !== 'authenticated' || !runtimeLoaded) return undefined;
    if (runtimeInfo.account_role && runtimeGen === authGeneration()) return undefined;
    const timer = setInterval(() => { loadRuntimeAndFetchers(true); }, 3000);
    return () => clearInterval(timer);
  }, [authState.status, runtimeLoaded, runtimeInfo.account_role, runtimeGen, loadRuntimeAndFetchers]);

  useEffect(() => {
    let mounted = true;
    const checkSession = async () => {
      try {
        const session = await fetchAuthSession();
        if (!mounted) return;
        if (session.authenticated) {
          setAuthState({ status: 'authenticated', user: session.user });
          return;
        }
        setGuestAccessEnabled(Boolean(session.guest_access_enabled));
        // 未登录打开站内链接(issue #213):总闸开时不停在登录卡,直接以游客进入并打开那一篇。
        if (session.guest_access_enabled && deepLinkArticleId(window.location.hash)) {
          try {
            const guest = await authQueue.run(async () => {
              const issued = await startGuestSession('deep_link');
              bumpAuthGeneration();
              return issued;
            });
            if (!mounted) return;
            setAuthState({ status: 'authenticated', user: guest.user });
            setGuestEntryHint(true);
            return;
          } catch { /* 进不了游客就落回登录页 */ }
        }
        if (mounted) setAuthState({ status: 'anonymous', user: null });
      } catch {
        if (mounted) setAuthState({ status: 'anonymous', user: null });
      }
    };
    checkSession();
    return () => {
      mounted = false;
    };
  }, []);

  useEffect(() => {
    // 已由登录预热载入(runtimeLoaded)或正在载入(ref 内部去重)时不再重复拉取
    if (authState.status !== 'authenticated' || runtimeLoaded) return;
    loadRuntimeAndFetchers();
  }, [authState.status, runtimeLoaded, loadRuntimeAndFetchers]);

  useEffect(() => {
    const resetToAnonymous = () => {
      bumpAuthGeneration();
      setSupportedMediaVariants([]);
      setRuntimeGen(-1);
      setAuthState({ status: 'anonymous', user: null });
      setAvailableFetchers([]);
      setRuntimeInfo(INITIAL_RUNTIME);
      setRuntimeLoaded(false);
      setSurfaceMode(null);
      writeStoredSurface(null);
      setGuestLogin(null);
    };
    // 401 处置(检视 F4,规则见 utils/authSession):旧身份发出的请求晚到即忽略;其余排进认证队列,轮到时
    // 按当时的代次再判一次——同批并发的 401 里第一个续期成功后代次已变,其余自然忽略。游客会话失效
    // (7 天到期或总闸关过一次)且总闸仍开时静默续上同一访客身份,冷却 60 秒防续期失败的循环。
    const handleAuthExpired = (event) => {
      const eventGen = event?.detail?.gen;
      if (Number.isInteger(eventGen) && eventGen !== authGeneration()) return;
      authQueue.run(async () => {
        const decision = decideAuthExpired({
          eventGen,
          currentGen: authGeneration(),
          isGuest: isGuestRef.current,
          now: Date.now(),
          lastResumeAt: guestResumeAtRef.current,
        });
        if (decision === 'ignore') return;
        if (decision === 'resume') {
          guestResumeAtRef.current = Date.now();
          try {
            const session = await fetchAuthSession();
            if (session.guest_access_enabled) {
              const guest = await startGuestSession('return');
              bumpAuthGeneration();
              setRuntimeGen(-1);
              setAuthState({ status: 'authenticated', user: guest.user });
              setRuntimeLoaded(false);
              setReaderEpoch((n) => n + 1);
              return;
            }
            setGuestAccessEnabled(false);
            resetToAnonymous();
            showToast('游客浏览已关闭，登录后继续阅读', 'info');
            return;
          } catch { /* 落到下面的常规过期处理 */ }
        }
        resetToAnonymous();
        showToast('登录已过期，请重新登录。', 'error');
      });
    };
    window.addEventListener('dorami-auth-expired', handleAuthExpired);
    return () => window.removeEventListener('dorami-auth-expired', handleAuthExpired);
  }, [showToast]);

  // 登录拆两拍：onLogin 只做认证请求并返回会话；界面切换延后到 LoginScreen
  // 播完「跃迁」转场后经 onLoginComplete 提交（reduced-motion 时立即提交）。
  // 认证成功即预热 runtime/fetchers——跃迁的 1.2s 足够拉完,闪光退去时直达完整主界面。
  // 改认证 Cookie 的请求一律经 authQueue 串行,Cookie 换身份的同一刻推进会话代次(检视 F4)。
  const loginThroughQueue = (username, password) => authQueue.run(async () => {
    const session = await loginAdmin(username, password);
    bumpAuthGeneration();
    return session;
  });
  const handleLogin = async (username, password) => {
    const session = await loginThroughQueue(username, password);
    loadRuntimeAndFetchers();
    return session;
  };
  // 叠层登录(游客 → 账号)不预热 runtime:主界面在登录完成时整体卸载、拉到新 runtime 后再挂载(检视 F2)。
  const handleGuestOverlayLogin = (username, password) => loginThroughQueue(username, password);

  // 登录页「游客登录」(issue #213):签发游客会话,落到游客版早报。
  const handleGuestEnter = useCallback(async () => {
    const guest = await authQueue.run(async () => {
      const issued = await startGuestSession('login_page');
      bumpAuthGeneration();
      return issued;
    });
    setAuthState({ status: 'authenticated', user: guest.user });
  }, []);

  // 游客点「登录」(轨底 / 我的 / 设置柜 / 登录提示 / 入场提示 / 问答行内):登录页叠在阅读器之上;
  // 回跳目标取这一刻眼前正在看的那篇(检视 F3),没有就落早报。参数一概不用(可直接当 onClick)。
  const openGuestLogin = useCallback(() => {
    setLoginPrompt((current) => ({ ...current, open: false }));
    setGuestLogin({ returnArticleId: visibleArticleRef.current });
  }, []);
  const closeGuestLogin = useCallback(() => setGuestLogin(null), []);

  // 跃迁抵达幕(三段式,全局隐出/隐入版):hold = 与登录侧幕布全亮帧同帧接管
  // (切换藏在平色主题幕布背后,无白光无暗角)→ settle = 幕布静置一拍(数据未就绪时
  //   兼任延迟护罩,浮现着陆提示,不落朴素加载屏)→ fading = 幕布淡出、主界面显影。
  // 演出本身即登录确认,cinematic 路径不再叠「已登录」toast。
  const [arrival, setArrival] = useState(null);
  const settleStartRef = useRef(0);

  const handleLoginComplete = useCallback((session, opts) => {
    setAuthState({ status: 'authenticated', user: session.user });
    if (opts?.cinematic) {
      setArrival('hold');
    } else {
      showToast(session.user?.username ? `已登录 · ${session.user.username}` : '已登录', 'success');
    }
  }, [showToast]);

  // 游客登录成功:在看的那篇按深链机制重新打开;阅读器的重挂由 key 里的 account_role 驱动——
  // runtime 在登录请求返回后另行拉取,可能早于也可能晚于登录页退场,按角色变化重挂两种先后都只挂一次。
  const handleGuestLoginComplete = useCallback((session, opts) => {
    const returnArticleId = guestLogin?.returnArticleId || '';
    setGuestLogin(null);
    if (returnArticleId) setDeepLinkArticle(returnArticleId);
    // 身份切换(检视 F2 / F5):同一批更新里卸载主界面(旧游客阅读器来不及消费回跳)、复位 runtime,
    // 由载入 effect 拉新账号的 runtime 后重新挂载;管理员这次也落阅读器(回原处),不按默认落地界面去管理台。
    enterReader();
    setSupportedMediaVariants([]);
    setRuntimeGen(-1);
    setRuntimeInfo(INITIAL_RUNTIME);
    setRuntimeLoaded(false);
    handleLoginComplete(session, opts);
  }, [guestLogin, handleLoginComplete, enterReader]);

  // 登录提示(issue #213):组件经 utils/loginPrompt.requestLogin 或 api.js(后端 403 login_required /
  // 429 guest_quota_exhausted)派发;只对游客弹——正式账号收到这两个码属异常,照常走报错。
  useEffect(() => {
    const onLoginRequired = (event) => {
      if (!isGuestRef.current) return;
      lastLoginPromptAtRef.current = Date.now();
      setLoginPrompt({ open: true, request: event.detail || { action: 'generic' } });
    };
    window.addEventListener(LOGIN_REQUIRED_EVENT, onLoginRequired);
    return () => window.removeEventListener(LOGIN_REQUIRED_EVENT, onLoginRequired);
  }, []);

  // 深链直接以游客进入时提示一次「正以游客身份浏览 · 登录」(主界面就绪后才弹,免得落在载入屏上)。
  useEffect(() => {
    if (!guestEntryHint || !runtimeLoaded) return;
    setGuestEntryHint(false);
    showToast('正以游客身份浏览', 'info', { action: { label: '登录', onClick: openGuestLogin } });
  }, [guestEntryHint, runtimeLoaded, showToast, openGuestLogin]);

  useEffect(() => {
    if (arrival !== 'hold') return undefined;
    // 双 rAF:确保全亮幕布先以 opacity:1 上屏一帧,再进入静置段
    let raf2 = 0;
    const raf1 = requestAnimationFrame(() => {
      raf2 = requestAnimationFrame(() => {
        settleStartRef.current = performance.now();
        setArrival('settle');
      });
    });
    return () => { cancelAnimationFrame(raf1); if (raf2) cancelAnimationFrame(raf2); };
  }, [arrival]);

  useEffect(() => {
    // settle → fading:等 runtime 就绪(海外/慢网延迟护罩),幕布至少静置一拍再淡出
    // (原 700ms 是白光溶入时长;白光已弃用,只留短暂呼吸避免闪切)。
    if (arrival !== 'settle' || !runtimeLoaded) return undefined;
    const elapsed = performance.now() - settleStartRef.current;
    const timer = setTimeout(() => setArrival('fading'), Math.max(0, 260 - elapsed));
    return () => clearTimeout(timer);
  }, [arrival, runtimeLoaded]);

  useEffect(() => {
    if (arrival !== 'fading') return undefined;
    const timer = setTimeout(() => setArrival(null), 1050);
    return () => clearTimeout(timer);
  }, [arrival]);

  // 头像/账户字段就地更新（如改头像），让顶栏与设置面板即时同步，无需重登。
  const handleUserUpdated = useCallback((patch) => {
    setAuthState(prev => (
      prev.status === 'authenticated'
        ? { ...prev, user: { ...prev.user, ...patch } }
        : prev
    ));
  }, []);

  // 「优先显示中文」(issue #218):账号存服务端(乐观切换、失败回滚),游客只存本机;下发给阅读器与设置
  const titlePreference = useTitlePreferenceState({
    isGuest, user: authState.user, onUserUpdated: handleUserUpdated, showToast,
  });

  const handleLogout = async () => {
    try {
      await authQueue.run(async () => {
        try {
          await logoutAdmin();
        } finally {
          bumpAuthGeneration();
        }
      });
    } finally {
      // 退出登录:播放器随阅读器卸载而停止;同一标签页的会话恢复也清掉(issue #199)
      try { clearPlayerSession(window.sessionStorage); } catch { /* 存储不可用即无可清 */ }
      setSupportedMediaVariants([]);
      setRuntimeGen(-1);
      setAuthState({ status: 'anonymous', user: null });
      setAvailableFetchers([]);
      setRuntimeInfo(INITIAL_RUNTIME);
      setRuntimeLoaded(false);
      setSurfaceMode(null);
      writeStoredSurface(null);
    }
  };

  // readerView:布局分叉(导轨隐藏/阅读器整页)。读者角色恒为阅读器;admin 由 surfaceMode 决定。
  const readerView = isMobile || isReaderRole || (isAdminRole && surfaceMode === 'reader');
  const tabs = useMemo(() => [
    // short = 导轨图标下的常显微标签(可发现性波 v3.45,两字短名);label 全名留 tooltip 与页头
    { id: 'reader', icon: BookOpen, label: '阅读器', short: '阅读', onlyReader: true },
    { id: 'data', icon: Database, label: '知识台账', short: '台账', hideForReader: true },
    // 「节点」只留给部署意义(外网 / 内网节点、节点同步);采集这一侧统一叫「源」(issue #262 第三波)
    { id: 'fetch', icon: CloudDownload, label: '源管理', short: '来源', surface: 'collector' },
    { id: 'runs', icon: History, label: '任务与运行', short: '运行', surface: 'collector' },
    // 「接入集成」页签已并入设置柜(交付通道三卡→设置·接入集成组);页签瘦身改名「AI 日报」
    // (只剩日报运营面),id 改为 'brief'(历史 hash #/mcp 由 hashToRoute 归一兼容)。
    // issue #72:公共日报成为多个生成流程之一,页签改名「生成流程」(导轨短名「生成」);id 与 #/brief 不变。
    { id: 'brief', icon: Newspaper, label: '生成流程', short: '生成', surface: 'collector' },
    { id: 'admin', icon: ShieldCheck, label: '运维管理', short: '运维', adminOnly: true },
  ].filter(tab => {
    if (tab.onlyReader && !isReaderRole) return false;
    if (tab.hideForReader && isReaderRole) return false;
    if (tab.adminOnly && runtimeInfo.account_role !== 'admin') return false;
    if (tab.surface && !runtimeInfo[`${tab.surface}_enabled`]) return false;
    return true;
  }), [runtimeInfo, isReaderRole]);

  const fetchersById = useMemo(
    () => Object.fromEntries(availableFetchers.map(f => [f.id, f])),
    [availableFetchers],
  );

  // 账号身份标签：读者不感知部署「层」概念，只显示自己的角色。
  const roleLabel = isGuest ? '游客' : isReaderRole ? '读者' : '管理员';

  // ── 读者账号:应用导轨隐藏(阅读器视图轨独占,轨底头像菜单承接 设置/主题/退出)──
  useEffect(() => {
    // 无导轨即无页签切换;历史 hash(#/brief 等)一律归位到阅读器
    if (isReaderRole && activeTab !== 'reader') goTab('reader', { replace: true });
  }, [isReaderRole, activeTab, goTab]);

  // 品牌标题/副标题按账号视角区分：读者侧只讲「AI 资讯阅读」，不暴露归档/采集/分发。
  const brandTitle = isReaderRole ? '哆啦美' : '哆啦美·归档中枢';

  const brandSubtitle = useMemo(() => {
    if (isReaderRole) return 'AI 资讯阅读器';
    if (runtimeInfo.collector_enabled && !runtimeInfo.reader_enabled) return 'External Collector Archive';
    if (runtimeInfo.reader_enabled && !runtimeInfo.collector_enabled) return 'Reader Subscription Layer';
    return 'Dorami Agent Archive';
  }, [isReaderRole, runtimeInfo.collector_enabled, runtimeInfo.reader_enabled]);

  useEffect(() => {
    // 能力未载入前 tabs 为空,此时重定向会把深链(#/fetch 等书签)误弹回默认页——等载入后再判。
    if (!runtimeLoaded) return;
    if (!tabs.some(tab => tab.id === activeTab)) {
      goTab(tabs[0]?.id || 'data', { replace: true });
    }
  }, [activeTab, goTab, tabs, runtimeLoaded]);

  if (authState.status === 'checking') {
    return (
      <div className="checking-state app-shell flex min-h-screen items-center justify-center font-sans">
        <Loader2 className="mr-3 h-5 w-5 animate-spin text-blue-600" />
        <span className="text-sm font-semibold">正在检查登录状态</span>
      </div>
    );
  }

  if (authState.status !== 'authenticated' || (reviewPath && isGuest)) {
    return (
      <LoginScreen
        logoError={logoError}
        onLogoError={() => setLogoError(true)}
        onLogin={handleLogin}
        onLoginComplete={handleLoginComplete}
        guestEnabled={!reviewPath && guestAccessEnabled}
        onGuestEnter={handleGuestEnter}
      />
    );
  }

  // 抵达幕布:跨越「载入中 → 主界面」两个分支常驻,直到淡出完毕
  const arrivalOverlay = arrival ? (
    <div className={`app-arrive is-${arrival}`} aria-hidden="true">
      {arrival === 'settle' && !runtimeLoaded && (
        <span className="app-arrive-wait">
          <Loader2 className="h-4 w-4 animate-spin" />
          正在铺开你的资讯世界
        </span>
      )}
    </div>
  ) : null;

  // 运行能力就绪前不渲染主界面，避免读者态下 collector 界面/请求闪现（403）。
  if (!runtimeLoaded) {
    return (
      <div className="checking-state app-shell flex min-h-screen items-center justify-center font-sans">
        <Loader2 className="mr-3 h-5 w-5 animate-spin text-blue-600" />
        <span className="text-sm font-semibold">正在载入工作台</span>
        {arrivalOverlay}
      </div>
    );
  }

  if (reviewPath) {
    return (
      <main className="app-shell h-[var(--vh-full)] overflow-y-auto p-4 md:p-6 font-sans">
        <div className="mx-auto grid w-full max-w-5xl gap-4">
          <div className="flex items-center justify-between gap-3"><a href="/#/admin/analysis" className="action-button action-button-quiet">返回管理台</a><button type="button" className="action-button action-button-quiet" onClick={handleLogout}>退出账号</button></div>
          {isAdminRole ? <TabBoundary><TaxonomyReviewPanel showToast={showToast} proposalId={reviewPath[1] ? Number(reviewPath[1]) : null} /></TabBoundary> : <p role="alert" className="text-sm">此清单需要管理员账号，请退出后登录管理员账号</p>}
          <Toast {...toast} onClose={hideToast} />
        </div>
      </main>
    );
  }

  return (
    <TitlePreferenceContext.Provider value={titlePreference}>
    <div className={`${isMobile ? 'm-root' : 'app-shell'} font-sans${arrival === 'fading' ? ' app-arriving' : ''}`}>
      <AiGradientDefs />
      {arrivalOverlay}
      {/* ── lg+:左侧固定导轨(管理面),形制向阅读器视图轨靠拢:
             64px 带宽 / 32px 品牌位 / 图标+微标签钮(可发现性波 v3.45,全名留 tooltip)/
             轨底 = 阅读器·主题·设置 常态可见 + 头像退出钮。复用 reader-vrail-* 类族(已是全站轨语言)。 ── */}
      {!readerView && (
      <aside className="app-rail hidden lg:flex" aria-label="主导航">
        <div className="rail-brand" title={`${brandTitle} · ${brandSubtitle}`}>
          <BrandLogo rail logoError={logoError} onLogoError={() => setLogoError(true)} />
        </div>
        <nav className="flex w-full flex-col items-center gap-1" aria-label="页面">
          {tabs.map(tab => (
            <button
              key={tab.id}
              type="button"
              onClick={() => goTab(tab.id)}
              className={`reader-vrail-btn ${activeTab === tab.id ? 'is-on' : ''}`}
              aria-current={activeTab === tab.id ? 'page' : undefined}
              aria-label={tab.label}
            >
              <tab.icon className="h-[18px] w-[18px]" />
              <span className="reader-vrail-label">{tab.short || tab.label}</span>
              {tab.short && tab.short !== tab.label && <span className="reader-vrail-tip">{tab.label}</span>}
            </button>
          ))}
        </nav>
        {/* 轨底(可发现性波 v3.45):工具钮常态可见——hover 滑出菜单(2026-07-24 拍板)退役,
            上量后实证「常态只见头像」让新用户找不到设置;头像只剩退出一件事(两击防呆)。 */}
        <div className="reader-vrail-spring" />
        {/* 隐藏切换钮(v3.19):管理员也是读者——进入阅读器 standalone 整页形态,
            阅读器轨底有对称的「返回管理台」钮。 */}
        <button
          type="button"
          onClick={enterReader}
          className="reader-vrail-btn"
          aria-label="进入阅读器"
        >
          <BookOpen className="h-[18px] w-[18px]" />
          <span className="reader-vrail-label">阅读器</span>
        </button>
        <button
          type="button"
          onClick={toggleTheme}
          className="reader-vrail-btn"
          aria-label={effective === 'dark' ? '切换到亮色' : '切换到暗色'}
        >
          {effective === 'dark' ? <Sun className="h-[18px] w-[18px]" /> : <Moon className="h-[18px] w-[18px]" />}
          <span className="reader-vrail-label">主题</span>
          <span className="reader-vrail-tip">{effective === 'dark' ? '切换亮色' : '切换暗色'}</span>
        </button>
        <button
          type="button"
          onClick={() => openSettings()}
          className="reader-vrail-btn"
          aria-label="设置"
        >
          <Settings className="h-[18px] w-[18px]" />
          <span className="reader-vrail-label">设置</span>
        </button>
        <RailLogoutAvatar
          avatar={authState.user?.avatar}
          username={authState.user?.username}
          roleLabel={roleLabel}
          onLogout={handleLogout}
          onLogoutHint={() => showToast('再次点击以退出登录', 'info')}
        />
      </aside>
      )}

      {/* ── lg 以下:保留移动顶栏(admin 的阅读器模式下隐藏,由阅读器视图轨承接) ── */}
      <header className={`app-header ${isMobile || (readerView && !isReaderRole) ? 'hidden' : 'flex'} items-center justify-between gap-4 px-5 sm:px-8 lg:hidden`}>
        <div className="flex min-w-0 items-center gap-3">
          <BrandLogo logoError={logoError} onLogoError={() => setLogoError(true)} />
        </div>

        <nav className="mobile-tabs flex max-w-full flex-1 items-center gap-1 overflow-x-auto">
          {tabs.map(tab => (
            <button
              key={tab.id}
              onClick={() => goTab(tab.id)}
              className={`nav-pill flex shrink-0 items-center gap-2 px-3 py-2 text-xs font-semibold ${activeTab === tab.id ? 'nav-pill-active' : 'text-slate-500'}`}
            >
              <tab.icon className="h-4 w-4" /> {tab.label}
            </button>
          ))}
        </nav>

        <div className="flex shrink-0 items-center gap-2">
          {isAdminRole && !readerView && (
            <button
              type="button"
              onClick={enterReader}
              className="icon-button"
              title="进入阅读器"
              aria-label="进入阅读器"
            >
              <BookOpen className="h-4.5 w-4.5" />
            </button>
          )}
          <button
            type="button"
            onClick={toggleTheme}
            className="icon-button"
            title={effective === 'dark' ? '切换到亮色' : '切换到暗色'}
            aria-label={effective === 'dark' ? '切换到亮色' : '切换到暗色'}
          >
            {effective === 'dark' ? <Sun className="h-4.5 w-4.5" /> : <Moon className="h-4.5 w-4.5" />}
          </button>
          <button
            type="button"
            onClick={() => openSettings()}
            className="icon-button"
            title="设置"
            aria-label="设置"
          >
            <Settings className="h-4.5 w-4.5" />
          </button>
          {authState.user?.avatar ? (
            <img
              src={authState.user.avatar}
              alt="头像"
              className="h-9 w-9 rounded-full object-cover shadow-sm ring-1 ring-black/5"
            />
          ) : (
            <div
              className="avatar-letter flex h-9 w-9 items-center justify-center rounded-full text-xs"
              style={{ '--avatar-h': avatarHue(authState.user?.username) }}
            >
              {avatarInitial(authState.user?.username)}
            </div>
          )}
          <button
            type="button"
            onClick={handleLogout}
            className="icon-button"
            title="退出登录"
            aria-label="退出登录"
          >
            <LogOut className="h-4.5 w-4.5" />
          </button>
        </div>
      </header>

      <Toast show={toast.show} message={toast.message} type={toast.type} action={toast.action} onClose={hideToast} />

      {/* 游客(issue #213):登录提示与叠层登录页。登录页叠在阅读器之上而非替换它——
          「返回继续逛逛」原样回到原处;登录成功后阅读器换 key 重挂。
          issue #230:叠层登录走层原语 LayerPage(手机壳里系统返回只关登录页、不关下面的正文;Esc 同「返回继续逛逛」;
          下层整片 inert)。 */}
      <LoginPrompt
        open={loginPrompt.open}
        request={loginPrompt.request}
        onClose={() => setLoginPrompt((current) => ({ ...current, open: false }))}
        onLogin={openGuestLogin}
      />
      {guestLogin && (
        <LayerPage className="guest-login-layer" role="dialog" modal inert="all" label="登录" onClose={closeGuestLogin}>
          <LoginScreen
            logoError={logoError}
            onLogoError={() => setLogoError(true)}
            onLogin={handleGuestOverlayLogin}
            onLoginComplete={handleGuestLoginComplete}
            fromGuest
            onBackToGuest={closeGuestLogin}
          />
        </LayerPage>
      )}

      {!isMobile && globalRunningIds.size > 0 && (
        <RunningWidget
          variant="floating"
          runningIds={globalRunningIds}
          fetchProgress={globalRunProgress}
          fetchersById={fetchersById}
          onViewRunning={viewRunningTasks}
        />
      )}

      {(settingsEverOpened || settingsOpen) && (
        <SettingsErrorBoundary
          open={settingsOpen}
          onLoadError={() => {
            settingsLoader.clearAllFailures();
            setSettingsOpen(false);
            setSettingsEverOpened(false);
            showToast('设置面板加载失败，请重试或刷新页面', 'error', {
              action: { label: '刷新页面', onClick: () => window.location.reload() },
            });
          }}
        >
          <Suspense fallback={null}>
            <LazySettingsHost
              isMobile={isMobile}
              open={settingsOpen}
              initialSection={settingsSection}
              subscribedCount={settingsMeta?.subscribedCount ?? null}
              onClose={() => setSettingsOpen(false)}
              theme={theme}
              onThemeChange={setTheme}
              runtimeInfo={runtimeInfo}
              readerSurface={readerView}
              username={authState.user?.username}
              avatar={authState.user?.avatar}
              onUserUpdated={handleUserUpdated}
              onLogout={() => { setSettingsOpen(false); handleLogout(); }}
              showToast={showToast}
              onArticlesChanged={markArticlesDirty}
              feedbackUnread={feedbackUnread}
              onFeedbackSeen={handleFeedbackSeen}
              onOpenAdminPodcast={openAdminPodcastQuota}
              onOpenAdminSync={openAdminSyncLink}
              onOpenAdminXQuota={openAdminXQuota}
              onGuestLogin={() => { setSettingsOpen(false); openGuestLogin(); }}
            />
          </Suspense>
        </SettingsErrorBoundary>
      )}

      <main
        className={`${readerView ? '' : 'ml-[var(--rail-w)] '}px-5 pt-[22px] pb-9 sm:px-7`}
        style={readerView ? { '--rail-w': '0px' } : undefined}
      >
        <div className="page-shell">
          {/* 阅读器:读者角色恒挂载;admin 经轨底切换钮进入(enterReader 挂载),退出后保持
              挂载但 is-off——阅读位置/订阅状态不丢。 */}
          {(isMobile || mountedTabs.has('reader')) && (
            <div className={`tab-panel${readerView && (isMobile || !isReaderRole || activeTab === 'reader') ? '' : ' is-off'}`}>
              <TabBoundary>
                <ReaderWorkspace
                  key={`${readerEpoch}:${runtimeInfo.account_role || ''}:${authState.user?.username || ''}:${authGeneration()}`}
                  mobile={isMobile}
                  surfaceActive={readerView && (isMobile || !isReaderRole || activeTab === 'reader')}
                  themePref={theme}
                  onSetTheme={setTheme}
                  showToast={showToast}
                  aiEnabled={runtimeInfo.ai_beta_enabled && runtimeInfo.llm_configured}
                  userSourcesEnabled={runtimeInfo.user_sources_enabled !== false}
                  personalDigestEnabled={runtimeInfo.personal_digest_enabled === true}
                  ondemand={runtimeInfo.ondemand || INITIAL_RUNTIME.ondemand}
                  standalone
                  account={authState.user}
                  onUserUpdated={handleUserUpdated}
                  themeDark={effective === 'dark'}
                  onToggleTheme={toggleTheme}
                  onOpenSettings={(section, meta) => openSettings(section, meta)}
                  onLogout={handleLogout}
                  onExitReader={isAdminRole ? exitReader : undefined}
                  feedbackUnread={feedbackUnread}
                  initialArticleId={deepLinkArticle}
                  onDeepLinkConsumed={clearDeepLink}
                  onGuestLogin={openGuestLogin}
                  onVisibleArticleChange={handleVisibleArticleChange}
                  guestAccessEnabled={guestAccessEnabled}
                />
              </TabBoundary>
            </div>
          )}
          {!isReaderRole && mountedTabs.has('data') && (
            <div className={`tab-panel${activeTab === 'data' && !readerView ? '' : ' is-off'}`}>
              <TabBoundary>
                <DataTab
                  availableFetchers={availableFetchers}
                  showToast={showToast}
                  isActive={activeTab === 'data'}
                  canManageArticles={runtimeInfo.collector_enabled}
                  isReader={runtimeInfo.reader_enabled}
                  articlesDirty={articlesDirty}
                  onArticlesRefreshed={clearArticlesDirty}
                  pendingFilter={pendingFocus?.tab === 'data' ? pendingFocus.payload : null}
                  onPendingFilterApplied={clearPendingFocus}
                  onFocusSource={focusSourceNode}
                />
              </TabBoundary>
            </div>
          )}
          {mountedTabs.has('fetch') && runtimeInfo.collector_enabled && (
            <div className={`tab-panel${activeTab === 'fetch' && !readerView ? '' : ' is-off'}`}>
              <TabBoundary>
                <FetchTab
                  isActive={activeTab === 'fetch' && !readerView}
                  availableFetchers={availableFetchers}
                  showToast={showToast}
                  view={nav.views.fetch}
                  setView={setFetchView}
                  onArticlesChanged={markArticlesDirty}
                  onRunsChanged={markRunsDirty}
                  onViewArticles={viewArticlesForSource}
                  onViewRuns={viewRunsForSource}
                  onViewFlows={() => jumpWithFocus('brief', null, null)}
                  onViewRunning={viewRunningTasks}
                  onSaveAsJob={saveSelectionAsJob}
                  pendingFocus={pendingFocus?.tab === 'fetch' ? pendingFocus.payload : null}
                  onPendingFocusApplied={clearPendingFocus}
                />
              </TabBoundary>
            </div>
          )}
          {mountedTabs.has('runs') && runtimeInfo.collector_enabled && (
            <div className={`tab-panel${activeTab === 'runs' && !readerView ? '' : ' is-off'}`}>
              <TabBoundary>
                <FetchRunsTab
                  availableFetchers={availableFetchers}
                  showToast={showToast}
                  onArticlesChanged={markArticlesDirty}
                  onRunsChanged={markRunsDirty}
                  isActive={activeTab === 'runs'}
                  runsDirty={runsDirty}
                  onRunsRefreshed={clearRunsDirty}
                  pendingFilter={pendingFocus?.tab === 'runs' ? pendingFocus.payload : null}
                  onPendingFilterApplied={clearPendingFocus}
                  pendingJobDraft={pendingJobDraft}
                  onPendingJobDraftApplied={clearPendingJobDraft}
                />
              </TabBoundary>
            </div>
          )}
          {mountedTabs.has('brief') && runtimeInfo.collector_enabled && (
            <div className={`tab-panel${activeTab === 'brief' && !readerView ? '' : ' is-off'}`}>
              <TabBoundary>
                <GenerationFlowsTab
                  showToast={showToast}
                  collectorEnabled={runtimeInfo.collector_enabled}
                  isAdmin={runtimeInfo.account_role === 'admin'}
                  isActive={activeTab === 'brief' && !readerView}
                  onOpenModelConfig={() => openSettings('credentials')}
                  onViewSource={focusSourceNode}
                />
              </TabBoundary>
            </div>
          )}
          {mountedTabs.has('admin') && runtimeInfo.account_role === 'admin' && (
            <div className={`tab-panel${activeTab === 'admin' && !readerView ? '' : ' is-off'}`}>
              <TabBoundary>
                <AdminOpsTab
                  showToast={showToast}
                  active={activeTab === 'admin' && !readerView}
                  currentUsername={authState.user?.username}
                  rootAdmin={!!runtimeInfo.root_admin}
                  onRefreshRuntime={refreshRuntime}
                  view={nav.views.admin}
                  setView={setAdminView}
                  pendingFocus={pendingFocus?.tab === 'admin' ? pendingFocus.payload : null}
                  onPendingFocusApplied={clearPendingFocus}
                  onOpenCredentials={() => openSettings('credentials')}
                  onArticlesChanged={markArticlesDirty}
                />
              </TabBoundary>
            </div>
          )}
        </div>
      </main>
    </div>
    </TitlePreferenceContext.Provider>
  );
}
