import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  Archive,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  EyeOff,
  FileText,
  FlaskConical,
  Inbox,
  ListChecks,
  ListPlus,
  Layers,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Save,
  ScanSearch,
  Wand2,
  X,
} from 'lucide-react';
import {
  bindIngestSource,
  fetchDailyStats,
  fetchFetchers,
  fetchIngestTokens,
  fetchFetchRuns,
  fetchRunningProgress,
  fetchSourceHealth,
  fetchSourceConfigNow,
  fetchSourceVisibility,
  setSourceAnalysis,
  ingestSourceAction,
  renameIngestSource,
  setSourceVisibility,
  triggerBatchFetch,
  triggerFetch,
  unbindIngestSource,
} from '../api';
import Sparkline from './charts/Sparkline';
import CustomNodeBuilder from './CustomNodeBuilder';
import SourceReviewSection from './SourceReviewSection';
import { BindAdd, BindList } from './admin/PushBindings';
import RegisterSourceDrawer from './admin/RegisterSourceDrawer';

// 高级目标「AI 自定义节点」暂不开放前端入口：后端流程保留，UI 入口与面板用此开关隐藏。
const ENABLE_CUSTOM_NODE_BUILDER = false;
import {
  groupByRole,
  labelFrom,
  sourceRoleOf,
  SOURCE_ROLES,
  SOURCE_CHANNEL_LABELS,
} from '../sourceTaxonomy';
import { healthMeta, errorTypeLabel, runStatusMeta } from '../statusMeta';
import { usePolling } from '../hooks/usePolling';
import { formatDateTime, formatRelativeTime } from '../utils/datetime';
import { collectionRunMessage, TEST_RUN_LIMIT } from '../utils/collection';
import { scrollBehavior } from '../motion';
import { ACQUISITION_LABELS, acquisitionOf, isGenerated, lastPushedAt, pushBindingsOf } from '../utils/sourceAcquisition';

// 健康态 → 信号灯样式（后端 SourceStateRecord 只有四态，无独立「告警」态，故灯位取四态 + 全部）。
const HEALTH_SIGNAL = { healthy: 'ok', failing: 'fail', running: 'running', never_run: 'idle' };

const SIGNAL_STATS = [
  { key: 'all', label: '全部' },
  { key: 'healthy', label: '正常', sig: 'ok' },
  { key: 'failing', label: '失败', sig: 'fail' },
  { key: 'running', label: '运行中', sig: 'running' },
  { key: 'never_run', label: '未运行', sig: 'idle' },
];

// 内容形态是节点目录的一级视图；标签与阅读器三个内容容器保持一致(issue #178 撤销「动态」,
// changelog / Release / 仓库与模型监控并入文章,由来源的默认内容类型区分)。
const CONTENT_SHAPES = [
  { key: 'article', label: '文章' },
  { key: 'podcast', label: '播客' },
  { key: 'social', label: '社交' },
];
// 版本更新 / 项目源的产出是短条目,计数量词用「条」
const ITEM_KIND_SHORT = new Set(['release', 'project']);
const CONTENT_SHAPE_LABELS = Object.fromEntries(CONTENT_SHAPES.map(item => [item.key, item.label]));

const REFRESH_SECONDS = 45;

// 抓取参数覆盖项持久化：只存「与 schema 默认值不同」的字段，key 见下。
const FETCH_CONFIGS_STORAGE_KEY = 'dorami.fetchConfigs';

function loadStoredConfigOverrides() {
  try {
    const raw = localStorage.getItem(FETCH_CONFIGS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}


function contentShapeOf(fetcher) {
  if (CONTENT_SHAPE_LABELS[fetcher.shape]) return fetcher.shape;
  if (fetcher.source_type === 'podcast' || fetcher.content_type === 'podcast_episode') return 'podcast';
  if (fetcher.content_type === 'social_post') return 'social';
  return 'article';
}

function shapeLabelOf(fetcher) {
  return CONTENT_SHAPE_LABELS[contentShapeOf(fetcher)] || '文章';
}

// 源管理列全部源(issue #262 第三波):没有抓取器的源(收录源 / 存量 / 系统 / 退役)也在目录里,
// 只是不能运行 / 试抓 / 编入采集任务;来路说明它从哪来。源怎么拿到内容有两样,并列(issue #344):
// 抓取(平台的抓取器去拿)与推送(收录令牌送来),口径在 utils/sourceAcquisition。
const ORIGIN_LABELS = { catalog: '目录', admin: '配置', reader: '自定', ingest: '收录', legacy: '存量', system: '系统' };
const isUnbound = (fetcher) => fetcher.bound === false;
const originLabelOf = (fetcher) => ORIGIN_LABELS[fetcher.origin] || '';

function channelLabelOf(fetcher) {
  if (fetcher.user_source) return 'RSS';
  if (isUnbound(fetcher)) return '无抓取';
  return labelFrom(SOURCE_CHANNEL_LABELS, fetcher.source_channel) || fetcher.content_type || '抓取';
}

const pushActorsOf = (fetcher) => pushBindingsOf(fetcher).map(binding => binding.actor).join('、');

// 行上「获取方式」一格的悬浮说明:抓取器是哪个、谁在推。
function acquisitionTitleOf(fetcher) {
  if (isGenerated(fetcher)) return '由平台的生成流程产出';
  const parts = [];
  if (!isUnbound(fetcher)) parts.push(`抓取器：${channelLabelOf(fetcher)}`);
  const actors = pushActorsOf(fetcher);
  if (actors) parts.push(`推送：${actors}`);
  return parts.join(' · ') || '没有抓取器，也没有推送';
}

export default function FetchTab({ isActive = true, availableFetchers, showToast, view, setView, onArticlesChanged, onRunsChanged, onViewArticles, onViewRuns, onViewFlows, onSaveAsJob, pendingFocus, onPendingFocusApplied }) {
  const [fetchLoading, setFetchLoading] = useState(false);
  const [healthByFetcher, setHealthByFetcher] = useState({});
  const [customNodes, setCustomNodes] = useState([]); // 私有用户源由 source-health 补入公共源目录之外
  const [trendBySource, setTrendBySource] = useState(null); // 7 日收录趋势 {days, bySource}(A 波)
  const [fetchConfigs, setFetchConfigs] = useState({});
  const [runningFetcherIds, setRunningFetcherIds] = useState(() => new Set());
  const [fetchProgress, setFetchProgress] = useState({});
  const progressSeenFetcherIdsRef = useRef(new Set());
  const [healthFilter, setHealthFilter] = useState('all');
  // 内容形态是节点目录的一级视图，不与其它形态混排；默认从文章目录进入。
  const [shapeFilter, setShapeFilter] = useState('article');
  // 信息角色筛选(官方/媒体/个人/榜单):与健康、内容形态正交;点击过滤、再点还原。
  const [roleFilter, setRoleFilter] = useState('all');

  // 批量选择模式(方案 A):常态零勾选框;进入模式后行首浮现勾选框、分组头可整组勾选,
  // 底部批量条承载动作(批量运行/存为采集任务),ESC 或「取消」退出。
  // 「检视选中」(accent 竖条)与「批量勾选」(wash 底)两种选中语义并存、可叠加。
  const [selectMode, setSelectMode] = useState(false);
  const [checkedIds, setCheckedIds] = useState(() => new Set());
  const shapeTabRefs = useRef({});
  const exitSelectMode = useCallback(() => { setSelectMode(false); setCheckedIds(new Set()); }, []);
  const toggleChecked = useCallback((id) => setCheckedIds(prev => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  }), []);
  const selectShape = useCallback((shapeKey) => {
    if (shapeKey === shapeFilter) return;
    setShapeFilter(shapeKey);
    setHealthFilter('all');
    setRoleFilter('all');
    // 一级内容目录彼此独立，批量勾选不能跨目录残留。
    setCheckedIds(new Set());
  }, [shapeFilter]);
  const handleShapeTabKeyDown = useCallback((event, index) => {
    let nextIndex = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % CONTENT_SHAPES.length;
    if (event.key === 'ArrowLeft') nextIndex = (index - 1 + CONTENT_SHAPES.length) % CONTENT_SHAPES.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = CONTENT_SHAPES.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    const nextShape = CONTENT_SHAPES[nextIndex];
    selectShape(nextShape.key);
    requestAnimationFrame(() => shapeTabRefs.current[nextShape.key]?.focus());
  }, [selectShape]);
  useEffect(() => {
    if (!selectMode) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') exitSelectMode(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selectMode, exitSelectMode]);
  const [healthRefreshing, setHealthRefreshing] = useState(false);
  const [expandedErrorFetcherIds, setExpandedErrorFetcherIds] = useState(() => new Set());
  const fetchConfigDefaultsRef = useRef({});
  const [highlightedFetcherId, setHighlightedFetcherId] = useState(null);
  const sourceRowRefs = useRef({});

  // 常驻检视器：当前点选的节点 + 其近期运行 + 试抓状态。
  const [selectedNodeId, setSelectedNodeId] = useState(null);
  const [mobileInspectorOpen, setMobileInspectorOpen] = useState(false);
  const [inspectorRuns, setInspectorRuns] = useState([]);
  const [inspectorRunsLoading, setInspectorRunsLoading] = useState(false);
  const [previewByNode, setPreviewByNode] = useState({});

  // 公共源目录由本页自己刷新(连退役源一起取):App 登录时取的 availableFetchers 只是首屏兜底,
  // 之后推送新建的收录临时源要随健康刷新 / 轮询出现,不能等整页刷新(检视 R1 #1);
  // 退役源默认不列(「含已退役」切换只是前端过滤)。本页内列入 / 改名的结果以 patches 即时覆盖,
  // 服务端值与之一致,重取不会把它们冲掉。
  const [liveCatalog, setLiveCatalog] = useState(null);
  const [showRetired, setShowRetired] = useState(false);
  const [patches, setPatches] = useState({});
  const [renaming, setRenaming] = useState(null); // { id, name }
  // 推送绑定(issue #344):检视器「推送」区的令牌下拉、登记来源的抽屉。
  const [ingestTokens, setIngestTokens] = useState([]);
  const [bindBusy, setBindBusy] = useState(''); // 'add' | 绑定行的 key
  const [registerOpen, setRegisterOpen] = useState(false);
  const loadIngestTokens = useCallback(async () => {
    try {
      const res = await fetchIngestTokens();
      setIngestTokens(res.items || []);
    } catch (e) {
      console.error(e); // 取不到令牌:「推送」区只是没有下拉,其余照常
    }
  }, []);
  // 页签切回来时重取令牌:在运维页签发(哪怕是第一个)/ 吊销之后回到这里,「推送」区立刻跟上,
  // 不必等下一轮轮询(检视 R2 #7)。组件一直挂着,靠 isActive 才知道自己又被看见了。
  useEffect(() => { if (isActive) loadIngestTokens(); }, [isActive, loadIngestTokens]);
  const loadCatalog = useCallback(async () => {
    try {
      const list = await fetchFetchers({ includeRetired: true });
      if (Array.isArray(list)) setLiveCatalog(list);
    } catch (e) {
      console.error(e); // 目录刷新失败静默降级:沿用上一份(或 App 的首屏目录)
    }
  }, []);
  useEffect(() => { loadCatalog(); }, [loadCatalog]);

  useEffect(() => {
    const overrides = loadStoredConfigOverrides();
    const initialConfigs = {};
    const defaults = {};
    availableFetchers.forEach(fetcher => {
      const cfg = {};
      const defaultCfg = {};
      const paramByField = {};
      (fetcher.parameters || []).forEach(param => {
        paramByField[param.field] = param;
        cfg[param.field] = param.default;
        defaultCfg[param.field] = param.default;
      });
      const ov = overrides[fetcher.id];
      if (ov && typeof ov === 'object' && !Array.isArray(ov)) {
        Object.entries(ov).forEach(([field, value]) => {
          const param = paramByField[field];
          if (!param) return; // 陈旧字段：schema 已无此参数，忽略
          // 类型不符时安全回退默认值
          if (param.type === 'number' && typeof value !== 'number') return;
          if (param.type === 'boolean' && typeof value !== 'boolean') return;
          cfg[field] = value;
        });
      }
      initialConfigs[fetcher.id] = cfg;
      defaults[fetcher.id] = defaultCfg;
    });
    fetchConfigDefaultsRef.current = defaults;
    setFetchConfigs(initialConfigs);
  }, [availableFetchers]);

  // 把「与默认值不同」的覆盖项写回 localStorage（默认值不入库，让 schema 变更自然生效）。
  const persistConfigOverrides = useCallback((configs) => {
    const defaults = fetchConfigDefaultsRef.current;
    const overrides = {};
    Object.entries(configs).forEach(([fid, cfg]) => {
      const def = defaults[fid] || {};
      const diff = {};
      Object.entries(cfg).forEach(([field, value]) => {
        if (!Object.is(value, def[field])) diff[field] = value;
      });
      if (Object.keys(diff).length) overrides[fid] = diff;
    });
    try {
      localStorage.setItem(FETCH_CONFIGS_STORAGE_KEY, JSON.stringify(overrides));
    } catch { /* localStorage 不可用时静默降级，不影响本次会话内的参数 */ }
  }, []);

  // 读者面隐藏名单(管理面隐藏节点):观察期故障/内容缺陷时临时下架,不改代码即时生效。
  const [hiddenSourceIds, setHiddenSourceIds] = useState(() => new Set());
  const [visibilityBusyId, setVisibilityBusyId] = useState(null);

  useEffect(() => {
    fetchSourceVisibility()
      .then(data => setHiddenSourceIds(new Set(data.hidden_source_ids || [])))
      .catch(e => console.error(e)); // 读数失败静默降级:开关按未隐藏渲染,操作时仍会如实报错
  }, []);

  const toggleSourceHidden = useCallback(async (fetcher) => {
    const nextHidden = !hiddenSourceIds.has(fetcher.id);
    setVisibilityBusyId(fetcher.id);
    try {
      const data = await setSourceVisibility(fetcher.id, nextHidden);
      setHiddenSourceIds(new Set(data.hidden_source_ids || []));
      showToast(
        nextHidden ? `「${fetcher.name}」已在读者面隐藏` : `「${fetcher.name}」已恢复读者面可见`,
        'success'
      );
    } catch (e) {
      showToast(e.message || '更新源可见性失败', 'error');
    } finally {
      setVisibilityBusyId(null);
    }
  }, [hiddenSourceIds, showToast]);

  // 「本机分析」开关(issue #263):同步建出来的源默认关。只对本机自己抓到的条目起作用——
  // 同步来的条目用上游的分析结果,不在本机重复分析。目录没带这个字段(旧后端)时按开着渲染。
  const [analysisBusyId, setAnalysisBusyId] = useState(null);
  const analysisEnabledOf = (fetcher) => fetcher.ai_analysis_enabled !== false;
  const toggleSourceAnalysis = useCallback(async (fetcher) => {
    const next = fetcher.ai_analysis_enabled === false;
    setAnalysisBusyId(fetcher.id);
    try {
      const data = await setSourceAnalysis(fetcher.id, next);
      const enabled = data?.ai_analysis_enabled !== false;
      setPatches(prev => ({ ...prev, [fetcher.id]: { ...(prev[fetcher.id] || {}), ai_analysis_enabled: enabled } }));
      showToast(enabled ? `已开启「${fetcher.name}」的本机分析` : `已关闭「${fetcher.name}」的本机分析`, 'success');
    } catch (e) {
      showToast(e.message || '更新本机分析开关失败', 'error');
    } finally {
      setAnalysisBusyId(null);
    }
  }, [showToast]);

  const loadSourceHealth = useCallback(async () => {
    loadCatalog(); // 目录与健康一起刷新:挂载 / 轮询 / 手动刷新 / 抓取完成都会带出新建的收录源
    loadIngestTokens(); // 令牌也一起:在运维页签发 / 吊销之后回到这里,「推送」区与登记抽屉的下拉要跟上
    try {
      const healthItems = await fetchSourceHealth();
      setHealthByFetcher(Object.fromEntries(healthItems.map(item => [item.fetcher_id, item])));
      // 用户自定源不进入公共节点目录，由健康汇总补入「自定源」分组。共享 Podcast
      // 已由 /api/fetchers 作为逻辑节点返回，不在这里重复构造。
      setCustomNodes(healthItems.filter(item => item.user_source).map(item => ({
        id: item.fetcher_id,
        name: item.name,
        icon: '',
        desc: item.desc || item.feed_url || '',
        content_type: item.content_type || (item.source_type === 'podcast' ? 'podcast_episode' : 'rss_article'),
        shape: item.shape || (item.source_type === 'podcast' ? 'podcast' : 'article'),
        user_source: Boolean(item.user_source),
        source_type: item.source_type || '',
        owner_username: item.owner_username || '',
        source_owner: item.source_owner || '',
        source_brand: item.source_brand || '',
        source_scope: item.source_scope || '',
        source_channel: item.source_channel || '',
        base_url: item.base_url || item.feed_url || '',
        provenance_tier: item.provenance_tier || '',
        signal_strength: item.signal_strength || '',
        noise_risk: item.noise_risk || '',
        fetch_reliability: item.fetch_reliability || '',
        feed_url: item.feed_url || '',
        is_active: item.is_active !== false,
      })));
    } catch (e) {
      // 健康读数是行内装饰,且本函数被挂载/抓取完成/定时刷新多点触发——
      // 失败静默降级(行内不渲染),不弹 toast 以免重复刷屏。
      console.error(e);
    }
    // 7 日收录趋势(A 每日聚合端点波):随健康刷新同步;失败静默,行内不渲染。
    try {
      const stats = await fetchDailyStats(7);
      const bySource = {};
      stats.articles.forEach(a => {
        if (!bySource[a.source_id]) bySource[a.source_id] = {};
        bySource[a.source_id][a.day] = (bySource[a.source_id][a.day] || 0) + a.count;
      });
      setTrendBySource({ days: stats.days, bySource });
    } catch { setTrendBySource(null); }
  }, [loadCatalog, loadIngestTokens]);

  useEffect(() => {
    loadSourceHealth();
  }, [loadSourceHealth]);

  const refreshSourceHealth = useCallback(async () => {
    setHealthRefreshing(true);
    try {
      await loadSourceHealth();
    } finally {
      setHealthRefreshing(false);
    }
  }, [loadSourceHealth]);

  // 静默轮询:健康数据每 REFRESH_SECONDS 后台刷新(页面隐藏时暂停)。
  // 无开关、无倒计时——「自动刷新」UI 已退役,数据保持最新对用户无感。
  usePolling(loadSourceHealth, REFRESH_SECONDS * 1000, { immediate: false });

  useEffect(() => {
    if (runningFetcherIds.size === 0) {
      setFetchProgress({});
      progressSeenFetcherIdsRef.current.clear();
      return undefined;
    }
    let cancelled = false;
    const tick = async () => {
      try {
        const data = await fetchRunningProgress();
        if (cancelled) return;
        const progress = data || {};
        Object.keys(progress).forEach(id => progressSeenFetcherIdsRef.current.add(id));
        setFetchProgress(progress);
        setRunningFetcherIds(prev => {
          let changed = false;
          const next = new Set(prev);
          prev.forEach(id => {
            if (
              progressSeenFetcherIdsRef.current.has(id)
              && (!progress[id] || progress[id].status === 'completed')
            ) {
              next.delete(id);
              changed = true;
            }
          });
          return changed ? next : prev;
        });
      } catch { /* ignore transient polling errors */ }
    };
    tick();
    const id = setInterval(tick, 1000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [runningFetcherIds]);

  // 健康状态维度：缺省健康记录视为「从未运行」。
  const statusOf = useCallback((fetcher) => (
    healthByFetcher[fetcher.id]?.health_status || 'never_run'
  ), [healthByFetcher]);

  const matchesHealth = useCallback((f) => healthFilter === 'all' || statusOf(f) === healthFilter, [healthFilter, statusOf]);
  const matchesShape = useCallback((f) => contentShapeOf(f) === shapeFilter, [shapeFilter]);
  const matchesRole = useCallback((f) => roleFilter === 'all' || sourceRoleOf(f) === roleFilter, [roleFilter]);

  // 目录全量 = 公共源目录(本页刷新的 liveCatalog,首屏兜底 App 的 availableFetchers;有无采集绑定都在,
  // 退役源按「含已退役」过滤)∪ 用户自定源;列入 / 改名的结果以 patches 覆盖。
  const allNodes = useMemo(() => (
    [...(liveCatalog ?? availableFetchers).filter(node => showRetired || !node.retired), ...customNodes]
      .map(node => (patches[node.id] ? { ...node, ...patches[node.id] } : node))
  ), [liveCatalog, availableFetchers, customNodes, showRetired, patches]);

  // 内容形态是一级 Tab；健康和角色是当前 Tab 内的两个联动筛选轴。
  // 每个筛选轴的数字都排除自身、纳入另一轴，避免展示一个实际点进去却为空的全局数字。
  const healthCounts = useMemo(() => {
    const scoped = allNodes.filter(f => matchesRole(f) && matchesShape(f));
    const counts = { all: scoped.length };
    scoped.forEach(f => { const st = statusOf(f); counts[st] = (counts[st] || 0) + 1; });
    return counts;
  }, [allNodes, matchesRole, matchesShape, statusOf]);

  const shapeCounts = useMemo(() => {
    const counts = {};
    allNodes.forEach(f => {
      const shape = contentShapeOf(f);
      counts[shape] = (counts[shape] || 0) + 1;
    });
    return counts;
  }, [allNodes]);

  const roleCounts = useMemo(() => {
    const counts = {};
    allNodes
      .filter(f => matchesShape(f) && matchesHealth(f))
      .forEach(f => { const r = sourceRoleOf(f); counts[r] = (counts[r] || 0) + 1; });
    return counts;
  }, [allNodes, matchesHealth, matchesShape]);

  // 当前健康档在所选角色下为空时回落「全部」:角色点选永远有结果,不出现死空态。
  useEffect(() => {
    if (healthFilter !== 'all' && (healthCounts[healthFilter] || 0) === 0) setHealthFilter('all');
  }, [healthCounts, healthFilter]);

  const visibleFetchers = useMemo(
    () => allNodes.filter(f => matchesHealth(f) && matchesShape(f) && matchesRole(f)),
    [allNodes, matchesHealth, matchesShape, matchesRole],
  );

  // 调度板：按信息角色（官方/媒体/个人/榜单）分组，组内节点按「公司名 → 节点名」平铺。
  // 与阅读器源栏、发现页同一套词汇；组头即角色，故节点行上不再重复挂角色胶囊。
  const groupedBoard = useMemo(() => groupByRole(visibleFetchers), [visibleFetchers]);

  // 默认选中第一个失败节点（最需关注），否则第一个可见节点；已选节点仍可见时保持不变。
  useEffect(() => {
    if (selectedNodeId && visibleFetchers.some(f => f.id === selectedNodeId)) return;
    const failing = visibleFetchers.find(f => statusOf(f) === 'failing');
    const next = failing || visibleFetchers[0];
    setSelectedNodeId(next ? next.id : null);
  }, [visibleFetchers, statusOf, selectedNodeId]);

  // 检视器选中节点时拉取该节点近期运行记录（最近 5 条）。
  useEffect(() => {
    if (!selectedNodeId) { setInspectorRuns([]); return undefined; }
    let cancelled = false;
    setInspectorRunsLoading(true);
    fetchFetchRuns({ fetcher_id: selectedNodeId }, 5)
      .then(body => { if (!cancelled) setInspectorRuns(Array.isArray(body?.items) ? body.items : []); })
      .catch(() => { if (!cancelled) setInspectorRuns([]); })
      .finally(() => { if (!cancelled) setInspectorRunsLoading(false); });
    return () => { cancelled = true; };
  }, [selectedNodeId]);

  // 接收来自知识台账「数据来源」列的定位请求：清空筛选、选中并高亮该节点。
  useEffect(() => {
    if (!pendingFocus?.source_id) return;
    if (allNodes.length === 0) return; // 源目录尚未就绪，等下一轮
    const sid = pendingFocus.source_id;
    const fetcher = allNodes.find(node => node.id === sid);
    onPendingFocusApplied?.();
    if (!fetcher) {
      showToast?.('该来源在源目录中没有对应条目', 'info');
      return;
    }
    setView('catalog');
    setHealthFilter('all');
    setShapeFilter(contentShapeOf(fetcher));
    setRoleFilter('all');
    setCheckedIds(new Set());
    setSelectedNodeId(sid);
    setHighlightedFetcherId(sid);
  }, [pendingFocus, allNodes, onPendingFocusApplied, showToast, setView]);

  // 高亮目标行：下一帧滚动到视野中央，短暂高亮后自动消退。
  useEffect(() => {
    if (!highlightedFetcherId) return undefined;
    const raf = requestAnimationFrame(() => {
      sourceRowRefs.current[highlightedFetcherId]?.scrollIntoView({ behavior: scrollBehavior(), block: 'center' });
    });
    const timer = setTimeout(() => setHighlightedFetcherId(null), 2400);
    return () => {
      cancelAnimationFrame(raf);
      clearTimeout(timer);
    };
  }, [highlightedFetcherId]);

  const toggleErrorExpanded = (fetcherId) => {
    setExpandedErrorFetcherIds(prev => {
      const next = new Set(prev);
      if (next.has(fetcherId)) next.delete(fetcherId);
      else next.add(fetcherId);
      return next;
    });
  };

  const updateFetcherConfig = (fetcherId, field, value) => {
    setFetchConfigs(prev => {
      const next = {
        ...prev,
        [fetcherId]: { ...(prev[fetcherId] || {}), [field]: value },
      };
      persistConfigOverrides(next);
      return next;
    });
  };

  const paramOverrideDiff = useCallback((fetcherId) => {
    const cfg = fetchConfigs[fetcherId] || {};
    const def = fetchConfigDefaultsRef.current[fetcherId] || {};
    const diff = {};
    Object.entries(cfg).forEach(([field, value]) => {
      if (!Object.is(value, def[field])) diff[field] = value;
    });
    return diff;
  }, [fetchConfigs]);

  const selectNode = (fetcherId) => {
    setSelectedNodeId(fetcherId);
    setMobileInspectorOpen(true);
  };

  const runSingleFetcher = useCallback((fetcher) => {
    if (runningFetcherIds.has(fetcher.id)) return;
    progressSeenFetcherIdsRef.current.delete(fetcher.id);
    setRunningFetcherIds(prev => new Set(prev).add(fetcher.id));
    showToast(`开始抓取「${fetcher.name}」…`, 'info');
    onRunsChanged?.();
    triggerFetch(fetcher.id, fetchConfigs[fetcher.id] || {})
      .then((result) => {
        const saved = result?.saved_count ?? 0;
        const failed = result?.failed_count ?? 0;
        const analysisQueued = result?.analysis_queued_count ?? 0;
        showToast(`「${fetcher.name}」抓取完成：新增 ${saved} 条${analysisQueued ? `，已入队分析 ${analysisQueued} 篇` : ''}${failed ? `，失败 ${failed}` : ''}`, failed > 0 ? 'info' : 'success');
        loadSourceHealth();
        onArticlesChanged?.();
        onRunsChanged?.();
      })
      .catch(e => showToast(`「${fetcher.name}」抓取失败：${e.message || '未知错误'}`, 'error'))
      .finally(() => {
        setRunningFetcherIds(prev => {
          const next = new Set(prev);
          next.delete(fetcher.id);
          return next;
        });
      });
  }, [runningFetcherIds, fetchConfigs, showToast, onRunsChanged, onArticlesChanged, loadSourceHealth]);

  // SourceConfig 节点经 source-configs 通道触发；registry 端点不认识其运行时 source_id。
  const runSourceConfigFetch = useCallback((fetcher) => {
    if (runningFetcherIds.has(fetcher.id)) return;
    setRunningFetcherIds(prev => new Set(prev).add(fetcher.id));
    showToast(`开始抓取「${fetcher.name}」…`, 'info');
    onRunsChanged?.();
    fetchSourceConfigNow(fetcher.id)
      .then((result) => {
        const saved = result?.saved_count ?? result?.results?.[0]?.saved_count ?? 0;
        const analysisQueued = result?.analysis_queued_count ?? result?.results?.[0]?.analysis_queued_count ?? 0;
        showToast(`「${fetcher.name}」抓取完成：新增 ${saved} 条${analysisQueued ? `，已入队分析 ${analysisQueued} 篇` : ''}`, 'success');
        loadSourceHealth();
        onArticlesChanged?.();
        onRunsChanged?.();
      })
      .catch(e => showToast(`「${fetcher.name}」抓取失败：${e.message || '未知错误'}`, 'error'))
      .finally(() => {
        setRunningFetcherIds(prev => {
          const next = new Set(prev);
          next.delete(fetcher.id);
          return next;
        });
      });
  }, [runningFetcherIds, showToast, onRunsChanged, onArticlesChanged, loadSourceHealth]);

  // 批量运行：对给定节点集触发临时抓取（后台任务，聚合结果回来后统一提示）。
  const runFetchers = useCallback(async (ids, options = {}) => {
    if (ids.length === 0) return;
    setFetchLoading(true);
    onRunsChanged?.();
    ids.forEach(id => progressSeenFetcherIdsRef.current.delete(id));
    setRunningFetcherIds(prev => {
      const next = new Set(prev);
      ids.forEach(id => next.add(id));
      return next;
    });
    const items = ids.map(fetcherId => ({ fetcher_id: fetcherId, params: fetchConfigs[fetcherId] || {} }));
    let result = null;
    try {
      result = await triggerBatchFetch(items, options);
    } catch (e) {
      showToast(e.message || '批量抓取失败', 'error');
    }
    setFetchLoading(false);
    setRunningFetcherIds(prev => {
      const next = new Set(prev);
      ids.forEach(id => next.delete(id));
      return next;
    });
    if (result) {
      const successCount = ids.length - (result.failed_count || 0);
      const suffix = options.testLimit ? `（每源 ${options.testLimit} 条）` : '';
      showToast(
        collectionRunMessage(`批量抓取完成${suffix}`, result, successCount),
        result.failed_count ? 'error' : 'success',
      );
      loadSourceHealth();
      onArticlesChanged?.();
      onRunsChanged?.();
    }
    return result;
  }, [fetchConfigs, onRunsChanged, showToast, loadSourceHealth, onArticlesChanged]);

  // 公共 Podcast 与固化文章源完全共享批量语义;用户自定源走专用通道,没有采集绑定的源不能批量运行。
  const batchableFetchers = useMemo(
    () => visibleFetchers.filter(f => !f.user_source && !isUnbound(f)),
    [visibleFetchers],
  );

  const handleBatchRun = () => {
    const ids = batchableFetchers.map(f => f.id);
    if (ids.length === 0) return;
    runFetchers(ids);
  };

  // 勾选集批量运行 / 存为采集任务(按可见顺序,参数差量随行携带)。
  // 消费端同样过滤自定源(M12 防御层:即便勾选集里混入,也不发给 registry 批量接口)。
  const runChecked = () => {
    const ids = batchableFetchers.filter(f => checkedIds.has(f.id)).map(f => f.id);
    if (ids.length) runFetchers(ids);
  };
  const saveCheckedAsJob = () => {
    const ids = batchableFetchers.filter(f => checkedIds.has(f.id)).map(f => f.id);
    if (!ids.length) return;
    const per = {};
    ids.forEach(id => {
      const diff = paramOverrideDiff(id);
      if (Object.keys(diff).length) per[id] = diff;
    });
    onSaveAsJob?.({ fetcher_ids: ids, per_fetcher_params: per });
  };
  const checkAllVisible = () => setCheckedIds(new Set(batchableFetchers.map(f => f.id)));

  // 单节点试抓预览：以当前参数抓取 1 条（会入库，与既有「试抓」同口径），结果内嵌到检视器。
  const runNodePreview = useCallback(async (fetcher) => {
    setPreviewByNode(prev => ({ ...prev, [fetcher.id]: { status: 'running' } }));
    try {
      const result = await triggerBatchFetch(
        [{ fetcher_id: fetcher.id, params: fetchConfigs[fetcher.id] || {} }],
        { testLimit: TEST_RUN_LIMIT },
      );
      const saved = result?.saved_count ?? 0;
      const fetched = result?.fetched_count ?? result?.total_fetched ?? null;
      const failed = result?.failed_count ?? 0;
      setPreviewByNode(prev => ({
        ...prev,
        [fetcher.id]: { status: failed ? 'error' : 'done', saved, fetched, failed },
      }));
      loadSourceHealth();
      onArticlesChanged?.();
      onRunsChanged?.();
    } catch (e) {
      setPreviewByNode(prev => ({ ...prev, [fetcher.id]: { status: 'error', error: e.message || '试抓失败' } }));
    }
  }, [fetchConfigs, loadSourceHealth, onArticlesChanged, onRunsChanged]);

  const saveNodeAsJob = (fetcher) => {
    const diff = paramOverrideDiff(fetcher.id);
    onSaveAsJob?.({
      fetcher_ids: [fetcher.id],
      per_fetcher_params: Object.keys(diff).length ? { [fetcher.id]: diff } : {},
    });
  };

  // 收录临时源的治理(issue #262 第三波,从运维「收录」面板搬来):列入 → 观察期、读者发现页可见;改名。
  const admitSource = useCallback(async (fetcher) => {
    try {
      const res = await ingestSourceAction(fetcher.id, 'admit');
      setPatches(prev => ({
        ...prev,
        [fetcher.id]: { ...(prev[fetcher.id] || {}), admission_status: res?.admission_status || 'incubating', listing: 'listed' },
      }));
      showToast(`已列入 ${fetcher.name} · 读者发现页可见`, 'success');
    } catch (e) {
      showToast(e.message || '列入失败', 'error');
    }
  }, [showToast]);
  const saveRename = useCallback(async () => {
    const name = (renaming?.name || '').trim();
    if (!renaming || !name) return;
    try {
      const res = await renameIngestSource(renaming.id, name);
      setPatches(prev => ({ ...prev, [renaming.id]: { ...(prev[renaming.id] || {}), name: res?.name || name } }));
      setRenaming(null);
    } catch (e) {
      showToast(e.message || '改名失败', 'error');
    }
  }, [renaming, showToast]);

  // 推送绑定:从源这一边加、解令牌(与运维「收录令牌」抽屉是同一组接口);做完重取目录与令牌。
  const bindToken = useCallback(async (fetcher, tokenId) => {
    setBindBusy('add');
    try {
      await bindIngestSource(tokenId, fetcher.id);
      await Promise.all([loadCatalog(), loadIngestTokens()]);
      return true;
    } catch (e) {
      showToast(e.message || '绑定失败', 'error');
      return false;
    } finally {
      setBindBusy('');
    }
  }, [loadCatalog, loadIngestTokens, showToast]);
  const unbindToken = useCallback(async (fetcher, row) => {
    setBindBusy(row.key);
    try {
      await unbindIngestSource(row.id, fetcher.id);
      await Promise.all([loadCatalog(), loadIngestTokens()]);
    } catch (e) {
      showToast(e.message || '解绑失败', 'error');
    } finally {
      setBindBusy('');
    }
  }, [loadCatalog, loadIngestTokens, showToast]);
  // 检视器的「推送」区:在推这个源的令牌 + 加一个令牌。与「抓取」区并列。
  const renderPushSection = (fetcher) => {
    const bindings = pushBindingsOf(fetcher);
    const candidates = ingestTokens.filter(token => token.is_active && !bindings.some(b => b.token_id === token.id));
    if (!bindings.length && !candidates.length) return null;
    return (
      <section className="acq-panel">
        <div className="acq-panel-head">
          <h3 className="tools-title">推送</h3>
        </div>
        <div className="acq-panel-body is-list">
          <BindList
            rows={bindings.map(binding => ({
              key: `${fetcher.id}:${binding.token_id}`,
              id: binding.token_id,
              name: binding.actor,
              mono: binding.token_preview,
              pushedAt: binding.last_pushed_at,
              muted: !binding.is_active,
            }))}
            onUnbind={row => unbindToken(fetcher, row)}
            busyKey={bindBusy}
          />
          <BindAdd
            key={fetcher.id}
            label="令牌"
            groups={[{ options: candidates.map(token => ({ value: String(token.id), label: `${token.actor} · ${token.token_preview}` })) }]}
            onBind={value => bindToken(fetcher, Number(value))}
            onFocus={loadIngestTokens}
            busy={bindBusy === 'add'}
            selectClassName="node-param-input inspector-param-select"
          />
        </div>
      </section>
    );
  };
  // 登记完:重取目录与令牌,切到新源所在的内容类型并选中它。
  const handleRegistered = useCallback(async (res) => {
    await Promise.all([loadCatalog(), loadIngestTokens()]);
    // 新源默认归「媒体」、从没运行过:清掉角色与健康筛选,否则它被筛掉、选中会被改回旧的那一个。
    setRoleFilter('all');
    setHealthFilter('all');
    if (CONTENT_SHAPE_LABELS[res?.shape]) setShapeFilter(res.shape);
    if (res?.source_id) setSelectedNodeId(res.source_id);
  }, [loadCatalog, loadIngestTokens]);

  const renderParamInput = (fetcherId, param) => {
    const value = (fetchConfigs[fetcherId] || {})[param.field] ?? param.default ?? '';
    if (param.type === 'boolean') {
      const checked = typeof value === 'boolean' ? value : ['1', 'true', 'yes', 'on'].includes(String(value).toLowerCase());
      return (
        <button
          type="button"
          role="switch"
          aria-checked={checked}
          onClick={() => updateFetcherConfig(fetcherId, param.field, !checked)}
          className={`signal-switch ${checked ? 'signal-switch-on' : ''}`}
          aria-label={param.label || param.field}
        />
      );
    }
    if (Array.isArray(param.options) && param.options.length > 0) {
      return (
        <select value={value} onChange={event => updateFetcherConfig(fetcherId, param.field, event.target.value)} className="node-param-input inspector-param-select">
          {param.options.map(option => {
            const optionValue = typeof option === 'object' ? option.value : option;
            const optionLabel = typeof option === 'object' ? option.label : option;
            return <option key={optionValue} value={optionValue}>{optionLabel}</option>;
          })}
        </select>
      );
    }
    return (
      <input
        type={param.type || 'text'}
        value={value}
        onChange={event => updateFetcherConfig(fetcherId, param.field, param.type === 'number' ? Number(event.target.value) : event.target.value)}
        placeholder={param.placeholder || String(param.default ?? '')}
        className="inspector-param-input"
        aria-label={param.label || param.field}
      />
    );
  };

  const renderNode = (fetcher) => {
    const health = healthByFetcher[fetcher.id];
    const status = health?.health_status || 'never_run';
    const statusLabel = healthMeta(status).label;
    const isRunning = runningFetcherIds.has(fetcher.id);
    const progress = fetchProgress[fetcher.id];
    const errorMessage = health?.latest_error_message;
    const errorType = health?.latest_error_type;
    const isFailing = status === 'failing' && Boolean(errorMessage);
    const errorExpanded = expandedErrorFetcherIds.has(fetcher.id);
    const isSelected = selectedNodeId === fetcher.id;
    const totalArticles = health?.total_articles ?? 0;
    const consecutiveFailures = health?.consecutive_failures ?? 0;

    // 用户自定源仍走专用 source-config 通道;公共 Podcast 已并入统一通道;没有采集绑定的源不能运行 / 编入任务。
    const isUserSource = Boolean(fetcher.user_source);
    const unbound = isUnbound(fetcher);
    const acquisition = acquisitionOf(fetcher);
    const isBatchableNode = !isUserSource && !unbound;
    const shape = contentShapeOf(fetcher);
    const itemNoun = shape === 'podcast' ? '期' : ITEM_KIND_SHORT.has(fetcher.default_kind) ? '条' : shape === 'social' ? '则' : '篇';

    return (
      <div key={fetcher.id} ref={el => { sourceRowRefs.current[fetcher.id] = el; }}>
        <div
          role="button"
          tabIndex={0}
          onClick={() => selectNode(fetcher.id)}
          onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); selectNode(fetcher.id); } }}
          className={`board-node ${isSelected ? 'board-node-sel' : ''} ${selectMode && checkedIds.has(fetcher.id) ? 'board-node-checked' : ''} ${highlightedFetcherId === fetcher.id ? 'board-node-focus' : ''}`}
          title={isUserSource
            ? `读者自定源 · 创建者 ${fetcher.owner_username}${health?.latest_run_at ? ` · 上次运行 ${formatDateTime(health.latest_run_at)}` : ''}`
            : unbound
              ? `${fetcher.retired ? '已退役' : originLabelOf(fetcher) || '来路未知'} · ${pushActorsOf(fetcher) ? `推送：${pushActorsOf(fetcher)}` : '无抓取'}`
              : (health?.latest_run_at ? `上次运行 ${formatDateTime(health.latest_run_at)}` : '从未运行')}
        >
          {selectMode && (
            <input
              type="checkbox"
              className="h-4 w-4 cursor-pointer rounded"
              checked={isBatchableNode && checkedIds.has(fetcher.id)}
              disabled={!isBatchableNode}
              onClick={e => e.stopPropagation()}
              onChange={() => isBatchableNode && toggleChecked(fetcher.id)}
              aria-label={!isBatchableNode ? `${fetcher.name}(当前不可加入批量任务)` : `选择：${fetcher.name}`}
              title={isUserSource ? '用户自定源请用行内「立即运行」' : unbound ? '没有抓取器,不能编入批量任务' : undefined}
            />
          )}
          <span className={`signal-dot signal-dot-${HEALTH_SIGNAL[status] || 'idle'}`} title={statusLabel} />
          <span className="board-node-id">
            <span className="board-node-name" title={fetcher.name}>
              <span className="board-node-name-text">{fetcher.name}</span>
              {health?.watch?.alert && <span className="stamp stamp-warn" title={health.watch.recovery}>{health.watch.label}</span>}
              {/* 信息角色已由所在分组的组头承担,行上不再重复挂胶囊(同一信息画两遍即噪声) */}
              {/* 观察期:新节点批次质量验收转正前的集中观察标记(不进每日自动采集) */}
              {fetcher.admission_status === 'incubating' && (
                <span className="tier-pill incubating-pill" title="观察期:质量验收转正前不进每日自动采集">观察</span>
              )}
              {/* 读者面隐藏:发现页/源栏/文章流对读者不可见,采集照常 */}
              {hiddenSourceIds.has(fetcher.id) && (
                <span className="tier-pill reader-hidden-pill" title="读者面已隐藏:发现页与阅读器均不可见,订阅与归档保留">已隐藏</span>
              )}
              {/* 收录临时源:认不出出处时自动建,未列入目录;列入后进入观察期 */}
              {fetcher.admission_status === 'provisional' && !fetcher.retired && (
                <span className="tier-pill provisional-pill" title="临时源:收录时自动建,未列入目录;列入后读者发现页可见、进入观察期">临时</span>
              )}
              {fetcher.retired && (
                <span className="tier-pill reader-hidden-pill" title="已退役:不再采集,历史条目保留">已退役</span>
              )}
            </span>
            <span className="board-node-sid" title={fetcher.id}>{fetcher.id}</span>
          </span>
          {/* 获取方式(issue #344):抓取 / 推送 / 两样都有 / 都没有。内容形态由上面的页签表达,这里不再重复 */}
          <span
            className={`chip board-node-type ${acquisition === 'none' ? 'acq-none' : ''}`}
            title={acquisitionTitleOf(fetcher)}
          >
            {ACQUISITION_LABELS[acquisition]}
          </span>
          {/* 常驻占位保 grid 对齐;无数据时 Sparkline 返回 null,格空 */}
          <span className="board-node-trend" aria-hidden="true">
            {trendBySource?.bySource[fetcher.id] && (
              <Sparkline
                values={trendBySource.days.map(d => trendBySource.bySource[fetcher.id][d] || 0)}
                labels={trendBySource.days}
                height={14}
                title={`${fetcher.name} 近 7 日收录`}
              />
            )}
          </span>
          <span className="board-node-last">
            {/* 没有抓取器的源:这一格是最近一批推送的时间(没推过就是 —) */}
            <span className="board-node-last-time">{unbound ? formatRelativeTime(lastPushedAt(fetcher), '—') : formatRelativeTime(health?.latest_run_at)}</span>
            <span className={`board-node-last-res ${status === 'failing' ? 'is-bad' : ''}`}>
              {unbound
                ? `${fetcher.retired ? '已退役 · ' : ''}累计 ${totalArticles} ${itemNoun}`
                : status === 'failing'
                  ? (consecutiveFailures > 0 ? `连续 ${consecutiveFailures} 次失败` : '最近失败')
                  : status === 'running'
                    ? '运行中'
                    : `${statusLabel} · 累计 ${totalArticles} ${itemNoun}`}
            </span>
          </span>
          <span className="board-node-acts">
            {unbound ? (
              // 收录临时源的行内动作只有「列入」;其余无绑定源(存量 / 系统 / 退役)行上没有动作
              fetcher.origin === 'ingest' && fetcher.admission_status === 'provisional' && !fetcher.retired ? (
                <button
                  type="button"
                  className="board-node-act"
                  onClick={event => { event.stopPropagation(); admitSource(fetcher); }}
                  title="列入(读者发现页可见,进入观察期)"
                  aria-label={`列入 ${fetcher.name}`}
                >
                  <ListPlus className="h-3.5 w-3.5" />
                </button>
              ) : null
            ) : (
              <>
                <button
                  type="button"
                  className="board-node-act"
                  disabled={isRunning}
                  onClick={event => { event.stopPropagation(); isUserSource ? runSourceConfigFetch(fetcher) : runSingleFetcher(fetcher); }}
                  title="立即运行"
                  aria-label={`立即运行 ${fetcher.name}`}
                >
                  {isRunning ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                </button>
                {!isUserSource && (
                  <button
                    type="button"
                    className="board-node-act"
                    onClick={event => { event.stopPropagation(); selectNode(fetcher.id); runNodePreview(fetcher); }}
                    title="试抓预览"
                    aria-label={`试抓预览 ${fetcher.name}`}
                  >
                    <FlaskConical className="h-3.5 w-3.5" />
                  </button>
                )}
              </>
            )}
          </span>
        </div>

        {isFailing && (
          <div className="board-node-error">
            <button
              type="button"
              className="board-node-error-summary"
              onClick={() => toggleErrorExpanded(fetcher.id)}
              aria-expanded={errorExpanded}
              title={errorExpanded ? '收起失败详情' : '展开失败详情'}
            >
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span className="board-node-error-type">{errorTypeLabel(errorType)}</span>
              <span className={`board-node-error-msg ${errorExpanded ? '' : 'truncate'}`}>{errorMessage}</span>
              {health?.latest_failure_at && (
                <span className="board-node-error-time">{formatRelativeTime(health.latest_failure_at)}</span>
              )}
              {errorExpanded ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
            </button>
            {errorExpanded && (
              <div className="board-node-error-detail">
                <p className="board-node-error-detail-msg">{errorMessage}</p>
                <div className="board-node-error-detail-meta">
                  <span>类型：{errorTypeLabel(errorType)}</span>
                  {health?.latest_failure_at && <span>失败时间：{formatDateTime(health.latest_failure_at, '未知')}</span>}
                  <button type="button" className="board-node-error-link" onClick={() => onViewRuns?.(fetcher.id, { status: 'failed' })}>查看失败运行 →</button>
                </div>
              </div>
            )}
          </div>
        )}

        {isRunning && (
          <div className="board-node-progress">
            <RefreshCw className="h-3 w-3 animate-spin shrink-0" />
            <span>采集中</span>
            <div className="board-progress-bar">
              <i style={progress?.total ? { width: `${Math.min(100, Math.round((progress.current / progress.total) * 100))}%` } : { width: '35%' }} />
            </div>
            <span className="board-node-progress-count">
              {progress ? (progress.total ? `${progress.current} / ${progress.total}` : `${progress.current}`) : '排队中'}
            </span>
          </div>
        )}
      </div>
    );
  };

  const selectedFetcher = selectedNodeId
    ? (allNodes.find(n => n.id === selectedNodeId) || null)
    : null;

  const renderInspector = () => {
    if (!selectedFetcher) {
      return (
        <div className="inspector-empty">
          <Inbox className="h-7 w-7" />
          <p>从左侧调度板选择一个源</p>
        </div>
      );
    }
    const fetcher = selectedFetcher;
    const health = healthByFetcher[fetcher.id];
    const status = health?.health_status || 'never_run';
    const statusLabel = healthMeta(status).label;
    const isRunning = runningFetcherIds.has(fetcher.id);

    // 用户自定源没有公共节点参数/试抓语义，继续走专用简化检视器。
    if (fetcher.user_source) {
      const totalSourceItems = health?.total_articles ?? 0;
      const feedUrl = fetcher.feed_url || fetcher.base_url || fetcher.desc;
      return (
        <>
          <div className="inspector-head">
            <div className="inspector-head-top">
              <span className={`signal-dot signal-dot-${HEALTH_SIGNAL[status] || 'idle'}`} title={statusLabel} />
              <h2 className="inspector-title" title={fetcher.name}>{fetcher.name}</h2>
              <span className={`inspector-stamp inspector-stamp-${status}`}>{statusLabel}</span>
              <button type="button" className="inspector-close" onClick={() => setMobileInspectorOpen(false)} aria-label="关闭检视器">
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="inspector-sid">
              <span className="font-mono truncate" title={fetcher.id}>{fetcher.id}</span>
              <span className="inspector-sid-dot">
                {shapeLabelOf(fetcher)} · {channelLabelOf(fetcher)} · 自定源
              </span>
            </div>
          </div>

          <div className="inspector-body">
            <p className="inspector-desc">
              {`读者自助添加、目录未收录的 RSS 源 · 创建者 ${fetcher.owner_username || '未知'}`}
              {fetcher.is_active === false ? ' · 已停用（定时抓取跳过）' : ''}
            </p>

            {feedUrl && (
              <a className="inspector-url" href={feedUrl} target="_blank" rel="noreferrer" title="打开 feed 地址">
                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{feedUrl}</span>
              </a>
            )}

            <div className="inspector-metarow">
              <button type="button" className="inspector-metabtn" onClick={() => onViewArticles?.(fetcher.id)} title="查看该源收录的文章">
                <FileText className="h-3.5 w-3.5" />
                <span>收录文章</span>
                <b>{totalSourceItems}</b>
              </button>
              <button
                type="button"
                className="inspector-metabtn"
                disabled={isRunning || fetcher.is_active === false}
                onClick={() => runSourceConfigFetch(fetcher)}
                title={fetcher.is_active === false ? '该自定源已停用，请在运维管理恢复' : '立即抓取一次'}
              >
                {isRunning ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                <span>{isRunning ? '抓取中…' : '立即运行'}</span>
              </button>
            </div>

            {/* 读者可见性:与策展节点同一通道(临时下架止损),admin 对用户源同样可用 */}
            <div className={`inspector-visibility ${hiddenSourceIds.has(fetcher.id) ? 'is-hidden' : ''}`}>
              <EyeOff className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <div className="inspector-visibility-text">
                <span className="inspector-visibility-title">在读者面隐藏</span>
              </div>
              <button
                type="button"
                className="inspector-visibility-toggle"
                role="switch"
                aria-checked={hiddenSourceIds.has(fetcher.id)}
                aria-label={`在读者面隐藏 ${fetcher.name}`}
                disabled={visibilityBusyId === fetcher.id}
                onClick={() => toggleSourceHidden(fetcher)}
              >
                <span className={`ledger-switch ${hiddenSourceIds.has(fetcher.id) ? 'is-on' : ''}`} aria-hidden="true" />
              </button>
            </div>

            <dl className="inspector-facts">
              <div><dt>最近成功</dt><dd>{health?.latest_success_at ? formatDateTime(health.latest_success_at) : '—'}</dd></div>
              <div><dt>连续失败</dt><dd className="tabular-nums">{health?.consecutive_failures ?? 0}</dd></div>
              <div><dt>累计运行</dt><dd className="tabular-nums">{health?.total_runs ?? 0}</dd></div>
            </dl>

            {/* 治理动作在运维页:给一枚直达的链接,不写一句话指路(issue #291) */}
            <a className="sett-link inspector-link" href="#/admin/user-sources">运维 · 自定源</a>
          </div>
        </>
      );
    }

    // 没有抓取器的源(收录源 / 存量 / 系统 / 退役):看来路、累计条目、读者面可见性与推送绑定;收录源可列入 / 改名。
    if (isUnbound(fetcher)) {
      const totalSourceItems = health?.total_articles ?? 0;
      const isIngest = fetcher.origin === 'ingest';
      const isProvisional = fetcher.admission_status === 'provisional';
      const homepage = fetcher.homepage_url || fetcher.base_url || fetcher.feed_url;
      const isRenaming = renaming?.id === fetcher.id;
      const stamp = fetcher.retired ? '已退役' : isProvisional ? '临时' : originLabelOf(fetcher) || '无抓取';
      // 系统源的条目只由生成流程写入,推送不能往里写(后端拒收):不给绑定令牌的入口
      const generated = isGenerated(fetcher);
      const pushSection = fetcher.retired || generated ? null : renderPushSection(fetcher);
      return (
        <>
          <div className="inspector-head">
            <div className="inspector-head-top">
              <span className="signal-dot signal-dot-idle" title={ACQUISITION_LABELS[acquisitionOf(fetcher)]} />
              {isRenaming ? (
                <input
                  type="text"
                  value={renaming.name}
                  onChange={e => setRenaming({ ...renaming, name: e.target.value })}
                  onKeyDown={e => { if (e.key === 'Enter') saveRename(); if (e.key === 'Escape') setRenaming(null); }}
                  aria-label="源名称"
                  maxLength={120}
                  className="form-input form-input-inline"
                  autoFocus
                />
              ) : (
                <h2 className="inspector-title" title={fetcher.name}>{fetcher.name}</h2>
              )}
              <span className="inspector-stamp inspector-stamp-never_run">{stamp}</span>
              <button type="button" className="inspector-close" onClick={() => setMobileInspectorOpen(false)} aria-label="关闭检视器">
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="inspector-sid">
              <span className="font-mono truncate" title={fetcher.id}>{fetcher.id}</span>
              <span className="inspector-sid-dot">{shapeLabelOf(fetcher)} · {originLabelOf(fetcher) || '来路未知'}</span>
            </div>
          </div>

          <div className="inspector-body">
            {health?.watch && <dl className="inspector-facts">
              <div><dt>来源看护</dt><dd>{health.watch.label}</dd></div>
              <div><dt>调度状态</dt><dd>{{ scheduled: '已调度', not_scheduled: '未调度', disabled: '已停用', missed_schedule: '应跑未跑', invalid_schedule: '调度无效' }[health.watch.schedule_status] || '—'}</dd></div>
              <div><dt>连续无新增</dt><dd>{health.watch.empty_streak}</dd></div>
              <div><dt>最近新增</dt><dd>{health.watch.last_content_at ? formatDateTime(health.watch.last_content_at) : '—'}</dd></div>
              {health.watch.overdue_jobs.map((job) => <div key={job.job_id}><dt>任务 {job.job_id} 应运行</dt><dd>{formatDateTime(job.due_at)}</dd></div>)}
              {health.watch.recovery && <div><dt>建议操作</dt><dd>{health.watch.recovery}</dd></div>}
            </dl>}
            {fetcher.desc && <p className="inspector-desc">{fetcher.desc}</p>}

            {/* 系统源:内容由生成流程产出,开关、定时、往期都在「生成流程」页(issue #72) */}
            {isGenerated(fetcher) && (
              <button type="button" className="inspector-metabtn self-start" onClick={() => onViewFlows?.()} title="这个源的内容由生成流程产出">
                生成流程
              </button>
            )}

            {homepage && (
              <a className="inspector-url" href={homepage} target="_blank" rel="noreferrer" title="打开来源入口">
                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                <span className="truncate">{homepage}</span>
              </a>
            )}

            <div className="inspector-metarow">
              <button type="button" className="inspector-metabtn" onClick={() => onViewArticles?.(fetcher.id)} title="查看该源收录的条目">
                <FileText className="h-3.5 w-3.5" />
                <span>收录条目</span>
                <b>{totalSourceItems}</b>
              </button>
            </div>

            {!fetcher.retired && (
              <div className={`inspector-visibility ${hiddenSourceIds.has(fetcher.id) ? 'is-hidden' : ''}`}>
                <EyeOff className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <div className="inspector-visibility-text">
                  <span className="inspector-visibility-title">在读者面隐藏</span>
                  {/* 只留开关名看不出来的那一条后果(issue #291):收录源隐藏期间推送会被拒收 */}
                  {isIngest && <span className="inspector-visibility-hint">隐藏期间拒收推送</span>}
                </div>
                <button
                  type="button"
                  className="inspector-visibility-toggle"
                  role="switch"
                  aria-checked={hiddenSourceIds.has(fetcher.id)}
                  aria-label={`在读者面隐藏 ${fetcher.name}`}
                  disabled={visibilityBusyId === fetcher.id}
                  onClick={() => toggleSourceHidden(fetcher)}
                >
                  <span className={`ledger-switch ${hiddenSourceIds.has(fetcher.id) ? 'is-on' : ''}`} aria-hidden="true" />
                </button>
              </div>
            )}

            {isIngest && !fetcher.retired && (
              <div className="inspector-actions">
                {isProvisional && (
                  <button type="button" className="action-button action-button-primary inspector-act" onClick={() => admitSource(fetcher)}>
                    <ListPlus /> 列入
                  </button>
                )}
                {isRenaming ? (
                  <button type="button" className="action-button action-button-quiet inspector-act" onClick={saveRename}>
                    <Check /> 保存名称
                  </button>
                ) : (
                  <button type="button" className="action-button action-button-quiet inspector-act" onClick={() => setRenaming({ id: fetcher.id, name: fetcher.name })}>
                    <Pencil /> 改名
                  </button>
                )}
              </div>
            )}

            {/* 顺序与有抓取器的源一致:先抓取(这里只有一句「没有抓取器」),后推送 */}
            {!generated && (fetcher.retired || pushBindingsOf(fetcher).length === 0) && (
              <p className="inspector-hint">
                {fetcher.retired ? '已退役' : '没有抓取器'}
              </p>
            )}
            {pushSection}
          </div>
        </>
      );
    }

    const params = fetcher.parameters || [];
    const preview = previewByNode[fetcher.id];
    const totalItems = health?.total_articles ?? 0;
    const shape = contentShapeOf(fetcher);
    const collectedLabel = shape === 'podcast' ? '抓取播客' : ITEM_KIND_SHORT.has(fetcher.default_kind) ? '抓取条目' : shape === 'social' ? '抓取社交' : '抓取文章';

    return (
      <>
        <div className="inspector-head">
          <div className="inspector-head-top">
            <span className={`signal-dot signal-dot-${HEALTH_SIGNAL[status] || 'idle'}`} title={statusLabel} />
            <h2 className="inspector-title" title={fetcher.name}>{fetcher.name}</h2>
            <span className={`inspector-stamp inspector-stamp-${status}`}>{statusLabel}</span>
            <button type="button" className="inspector-close" onClick={() => setMobileInspectorOpen(false)} aria-label="关闭检视器">
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="inspector-sid">
            <span className="font-mono truncate" title={fetcher.id}>{fetcher.id}</span>
            <span className="inspector-sid-dot">{shapeLabelOf(fetcher)} · {channelLabelOf(fetcher)}</span>
          </div>
        </div>

        <div className="inspector-body">
          {health?.watch && <dl className="inspector-facts">
            <div><dt>来源看护</dt><dd>{health.watch.label}</dd></div>
            <div><dt>连续无新增</dt><dd>{health.watch.empty_streak}</dd></div>
            <div><dt>最近新增</dt><dd>{health.watch.last_content_at ? formatDateTime(health.watch.last_content_at) : '—'}</dd></div>
            {health.watch.overdue_jobs.map((job) => <div key={job.job_id}><dt>任务 {job.job_id} 应运行</dt><dd>{formatDateTime(job.due_at)}</dd></div>)}
          </dl>}
          {fetcher.desc && <p className="inspector-desc">{fetcher.desc}</p>}

          {fetcher.base_url && (
            <a className="inspector-url" href={fetcher.base_url} target="_blank" rel="noreferrer" title="打开来源入口">
              <ExternalLink className="h-3.5 w-3.5 shrink-0" />
              <span className="truncate">{fetcher.base_url}</span>
            </a>
          )}

          <div className="inspector-metarow">
            <button type="button" className="inspector-metabtn" onClick={() => onViewArticles?.(fetcher.id)} title={`查看该源${collectedLabel.replace('抓取', '抓取的')}`}>
              <FileText className="h-3.5 w-3.5" />
              <span>{collectedLabel}</span>
              <b>{totalItems}</b>
            </button>
            <button type="button" className="inspector-metabtn" onClick={() => onViewRuns?.(fetcher.id)} title="查看全部运行历史">
              <Activity className="h-3.5 w-3.5" />
              <span>运行历史</span>
            </button>
          </div>

          {/* 读者可见性:观察期故障/文章缺陷等场景临时下架,采集/归档照常,恢复即回归 */}
          <div className={`inspector-visibility ${hiddenSourceIds.has(fetcher.id) ? 'is-hidden' : ''}`}>
            <EyeOff className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <div className="inspector-visibility-text">
              <span className="inspector-visibility-title">在读者面隐藏</span>
            </div>
            <button
              type="button"
              className="inspector-visibility-toggle"
              role="switch"
              aria-checked={hiddenSourceIds.has(fetcher.id)}
              aria-label={`在读者面隐藏 ${fetcher.name}`}
              disabled={visibilityBusyId === fetcher.id}
              onClick={() => toggleSourceHidden(fetcher)}
            >
              <span className={`ledger-switch ${hiddenSourceIds.has(fetcher.id) ? 'is-on' : ''}`} aria-hidden="true" />
            </button>
          </div>

          {/* 本机分析:同步建出来的源默认关;打开后本机自己抓到的条目在本机分析 */}
          <div className="inspector-visibility">
            <ScanSearch className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <div className="inspector-visibility-text">
              <span className="inspector-visibility-title">本机分析</span>
              <span className="inspector-visibility-hint">
                只分析本机自己抓到的条目；同步来的条目用上游的分析结果。
              </span>
            </div>
            <button
              type="button"
              className="inspector-visibility-toggle"
              role="switch"
              aria-checked={analysisEnabledOf(fetcher)}
              aria-label={`本机分析 ${fetcher.name}`}
              disabled={analysisBusyId === fetcher.id}
              onClick={() => toggleSourceAnalysis(fetcher)}
            >
              <span className={`ledger-switch ${analysisEnabledOf(fetcher) ? 'is-on' : ''}`} aria-hidden="true" />
            </button>
          </div>

          <section className="acq-panel">
            <div className="acq-panel-head">
              <h3 className="tools-title">抓取</h3>
              <span className="acq-fetcher">{channelLabelOf(fetcher)}</span>
            </div>
            <div className="acq-panel-body">
              {params.length === 0 ? (
                <div className="inspector-empty-mini">该源无需抓取参数</div>
              ) : (
                <div className="inspector-params">
                  {params.map(param => (
                    <div key={param.field} className="inspector-param">
                      <label className="inspector-param-label" title={param.field}>
                        {param.label || param.field}
                        {param.hint && <span className="inspector-param-hint">{param.hint}</span>}
                      </label>
                      {renderParamInput(fetcher.id, param)}
                    </div>
                  ))}
                </div>
              )}

              <div className="inspector-actions">
                <button
                  type="button"
                  className="action-button action-button-primary inspector-act"
                  disabled={isRunning}
                  onClick={() => runSingleFetcher(fetcher)}
                >
                  {isRunning ? <RefreshCw className="animate-spin" /> : <Play className="fill-current" />} 立即运行
                </button>
                <button
                  type="button"
                  className="action-button action-button-quiet inspector-act"
                  disabled={preview?.status === 'running'}
                  onClick={() => runNodePreview(fetcher)}
                >
                  <FlaskConical /> 试抓预览
                </button>
                <button
                  type="button"
                  className="action-button action-button-quiet inspector-act"
                  onClick={() => saveNodeAsJob(fetcher)}
                >
                  <Save /> 存为采集任务
                </button>
              </div>

              {preview && (
                <div className="inspector-preview">
                  {preview.status === 'running' ? (
                    <div className="inspector-preview-head">
                      <span className="inspector-spin" /> 试抓中（每源 {TEST_RUN_LIMIT} 条）…
                    </div>
                  ) : preview.status === 'error' ? (
                    <div className="inspector-preview-head is-bad">
                      <AlertTriangle className="h-3.5 w-3.5" /> 试抓失败{preview.error ? `：${preview.error}` : ''}
                    </div>
                  ) : (
                    <>
                      <div className="inspector-preview-head">
                        试抓完成:新增 {preview.saved ?? 0} 条{preview.failed ? `，失败 ${preview.failed}` : ''}
                      </div>
                    </>
                  )}
                </div>
              )}

              <div className="acq-sec">
                <h4 className="micro-label">近期运行</h4>
                {inspectorRunsLoading ? (
                  <div className="inspector-empty-mini">加载中…</div>
                ) : inspectorRuns.length === 0 ? (
                  <div className="inspector-empty-mini">尚无运行记录，首次运行后这里会出现批次时间线</div>
                ) : (
                  <div className="inspector-runlist">
                    {inspectorRuns.map(run => {
                      const meta = runStatusMeta(run.status);
                      return (
                        <button
                          key={run.id}
                          type="button"
                          className="inspector-runrow"
                          onClick={() => onViewRuns?.(fetcher.id)}
                          title="查看运行历史"
                        >
                          <span className={`inspector-run-dot inspector-run-${meta.tone}`} />
                          <b>{meta.label}</b>
                          <span className="inspector-run-saved">+{run.saved_count ?? 0}</span>
                          {(run.skipped_count ?? 0) > 0 && (
                            <span className="inspector-run-skip">跳过 {run.skipped_count}</span>
                          )}
                          <time>{formatRelativeTime(run.started_at)}</time>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>
          </section>

          {renderPushSection(fetcher)}

          <SourceReviewSection source={fetcher} />
        </div>
      </>
    );
  };

  // 自定义节点构建器（暂关闭）：保留原路由分支，避免破坏 view 契约。
  if (ENABLE_CUSTOM_NODE_BUILDER && view === 'custom') {
    return (
      <div className="space-y-6">
        <div className="page-head">
          <h1 className="page-title">源管理</h1>
          <div className="page-head-actions">
            <div className="segmented-control">
              <button onClick={() => setView('catalog')} className="segmented-option"><Layers /> 源目录</button>
              <button onClick={() => setView('custom')} className="segmented-option segmented-option-active"><Wand2 /> AI 自定义源</button>
            </div>
          </div>
        </div>
        <CustomNodeBuilder showToast={showToast} />
      </div>
    );
  }

  const boardIsEmpty = groupedBoard.length === 0;

  return (
    <div className="nodes-shell">
      <div className="page-head">
        <h1 className="page-title">源管理</h1>
        <div className="page-head-actions">
          {ENABLE_CUSTOM_NODE_BUILDER && (
            <div className="segmented-control">
              <button onClick={() => setView('catalog')} className="segmented-option segmented-option-active"><Layers /> 源目录</button>
              <button onClick={() => setView('custom')} className="segmented-option"><Wand2 /> AI 自定义源</button>
            </div>
          )}
          <button
            type="button"
            onClick={() => { loadIngestTokens(); setRegisterOpen(true); }}
            className="action-button action-button-quiet min-h-[32px] px-3 text-xs"
          >
            <Plus /> 登记来源
          </button>
          <button
            type="button"
            onClick={() => setShowRetired(value => !value)}
            className="action-button action-button-quiet min-h-[32px] px-3 text-xs"
            aria-pressed={showRetired}
            title={showRetired ? '不再列出已退役的源' : '把已退役的源也列出来(不再采集,历史条目保留)'}
          >
            <Archive /> {showRetired ? '隐藏已退役' : '含已退役'}
          </button>
          <button
            type="button"
            onClick={() => (selectMode ? exitSelectMode() : setSelectMode(true))}
            className="action-button action-button-quiet min-h-[32px] px-3 text-xs"
            title={selectMode ? '退出批量选择(ESC)' : '勾选若干源后批量运行或存为采集任务'}
          >
            <ListChecks /> {selectMode ? '退出批量选择' : '批量选择'}
          </button>
          {!selectMode && (
            <button
              type="button"
              onClick={handleBatchRun}
              disabled={fetchLoading || batchableFetchers.length === 0}
              className="action-button action-button-primary min-h-[32px] px-3 text-xs"
              title="对当前筛选下所有有抓取器的源触发临时抓取"
            >
              {fetchLoading ? <RefreshCw className="animate-spin" /> : <Play className="fill-current" />} 批量运行 {batchableFetchers.length}
            </button>
          )}
        </div>
      </div>

      <div className="nodespaper">
        <div className="node-shape-tabs" role="tablist" aria-label="源内容类型" aria-orientation="horizontal">
          {CONTENT_SHAPES.map((shape, index) => (
            <button
              key={shape.key}
              ref={element => { shapeTabRefs.current[shape.key] = element; }}
              type="button"
              role="tab"
              id={`node-shape-tab-${shape.key}`}
              aria-controls="node-shape-panel"
              aria-selected={shapeFilter === shape.key}
              tabIndex={shapeFilter === shape.key ? 0 : -1}
              className={`node-shape-tab ${shapeFilter === shape.key ? 'is-active' : ''}`}
              onClick={() => selectShape(shape.key)}
              onKeyDown={event => handleShapeTabKeyDown(event, index)}
            >
              <span>{shape.label}</span>
              <span className="node-shape-count">{shapeCounts[shape.key] || 0}</span>
            </button>
          ))}
        </div>

        <div className="signal-strip" role="group" aria-label="当前内容类型的健康与角色筛选">
          {SIGNAL_STATS.map((stat, idx) => (
            <div key={stat.key} className="signal-stat-wrap">
              {idx === 1 && <span className="signal-strip-divider" />}
              <button
                type="button"
                className={`signal-stat ${healthFilter === stat.key ? 'signal-stat-on' : ''}`}
                aria-pressed={healthFilter === stat.key}
                disabled={stat.key !== 'all' && (healthCounts[stat.key] || 0) === 0}
                onClick={() => setHealthFilter(stat.key)}
              >
                {stat.sig && <span className={`signal-dot signal-dot-${stat.sig}`} />}
                <span className="signal-stat-n">{healthCounts[stat.key] || 0}</span>
                <span className="signal-stat-label">{stat.label}</span>
              </button>
            </div>
          ))}
          <span className="signal-strip-divider" />
          {SOURCE_ROLES.map(role => (
            <button
              key={role.key}
              type="button"
              className={`signal-stat ${roleFilter === role.key ? 'signal-stat-on' : ''}`}
              style={{ '--group-accent': role.accent }}
              aria-pressed={roleFilter === role.key}
              disabled={(roleCounts[role.key] || 0) === 0}
              title={role.blurb}
              onClick={() => setRoleFilter(prev => (prev === role.key ? 'all' : role.key))}
            >
              <span className="signal-role-marker" />
              <span className="signal-stat-n">{roleCounts[role.key] || 0}</span>
              <span className="signal-stat-label">{role.label}</span>
            </button>
          ))}
          <div className="signal-strip-tools">
            <button
              type="button"
              onClick={refreshSourceHealth}
              disabled={healthRefreshing}
              className="icon-button signal-refresh"
              title="立即刷新运行健康数据"
              aria-label="刷新运行健康数据"
            >
              <RefreshCw className={`h-4 w-4 ${healthRefreshing ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>


        <div
          className={`nodes-body ${mobileInspectorOpen ? 'inspector-open' : ''}`}
          role="tabpanel"
          id="node-shape-panel"
          aria-labelledby={`node-shape-tab-${shapeFilter}`}
        >
          <div className={`board ${selectMode ? 'is-selecting' : ''}`}>
            {boardIsEmpty ? (
              <div className="board-empty">
                <strong>
                  {healthFilter === 'all' && roleFilter === 'all'
                    ? `暂无${CONTENT_SHAPE_LABELS[shapeFilter]}源`
                    : `当前筛选下没有匹配的${CONTENT_SHAPE_LABELS[shapeFilter]}源`}
                </strong>
                {(healthFilter !== 'all' || roleFilter !== 'all') && (
                  <button
                    type="button"
                    className="action-button action-button-quiet min-h-[30px] px-3 text-xs"
                    onClick={() => {
                      setHealthFilter('all');
                      setRoleFilter('all');
                    }}
                  >
                    清除筛选
                  </button>
                )}
              </div>
            ) : (
              groupedBoard.map(section => (
                <div key={section.id} className="board-group">
                  <div className="board-group-head">
                    {selectMode && (() => {
                      // 组头全选与单行同一口径:用户自定源走专用采集通道,没有采集绑定的源不能批量。
                      const groupBatchable = section.fetchers.filter(f => !f.user_source && !isUnbound(f));
                      return (
                        <input
                          type="checkbox"
                          className="h-4 w-4 cursor-pointer rounded"
                          disabled={groupBatchable.length === 0}
                          checked={groupBatchable.length > 0 && groupBatchable.every(f => checkedIds.has(f.id))}
                          ref={el => {
                            if (!el) return;
                            const all = groupBatchable.length > 0 && groupBatchable.every(f => checkedIds.has(f.id));
                            const some = groupBatchable.some(f => checkedIds.has(f.id));
                            el.indeterminate = some && !all;
                          }}
                          onChange={() => setCheckedIds(prev => {
                            const next = new Set(prev);
                            const all = groupBatchable.every(f => next.has(f.id));
                            groupBatchable.forEach(f => { if (all) next.delete(f.id); else next.add(f.id); });
                            return next;
                          })}
                          aria-label={`选择整组：${section.label}`}
                        />
                      );
                    })()}
                    <span className="board-group-marker" style={{ '--group-accent': section.accent }} />
                    <span className="board-group-name" title={section.blurb}>{section.label}</span>
                    <span className="board-group-count">{section.fetchers.length} 个源</span>
                    <span className="board-group-rule" />
                  </div>
                  {section.fetchers.map(renderNode)}
                </div>
              ))
            )}
          </div>

          <aside className="board-inspector" aria-label="源检视器">
            {renderInspector()}
          </aside>
          {mobileInspectorOpen && <div className="inspector-scrim" onClick={() => setMobileInspectorOpen(false)} />}
        </div>

        {selectMode && (
          <div className="board-batchbar">
            <span className="board-batch-n">已选 {checkedIds.size} 个源</span>
            <button
              type="button"
              className="action-button action-button-primary"
              disabled={fetchLoading || checkedIds.size === 0}
              onClick={runChecked}
            >
              {fetchLoading ? <RefreshCw className="animate-spin" /> : <Play className="fill-current" />} 批量运行
            </button>
            <button
              type="button"
              className="action-button action-button-quiet"
              disabled={checkedIds.size === 0}
              onClick={saveCheckedAsJob}
            >
              <Save /> 存为采集任务
            </button>
            <span className="flex-1" />
            <button type="button" className="action-button action-button-quiet" onClick={checkAllVisible}>全选可见</button>
            <button type="button" className="action-button action-button-quiet" onClick={exitSelectMode}>取消</button>
          </div>
        )}
      </div>

      <RegisterSourceDrawer
        open={registerOpen}
        onClose={() => setRegisterOpen(false)}
        tokens={ingestTokens}
        onRegistered={handleRegistered}
        showToast={showToast}
      />
    </div>
  );
}
