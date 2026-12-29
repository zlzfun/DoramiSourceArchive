import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight, Loader2, Search, Tags, X } from 'lucide-react';
import { fetchInterestCatalog, fetchInterests, saveInterests } from '../api';
import { enqueueSave, flushPendingInterestSaves } from '../utils/interestSaveQueue';
import { scrollBehavior } from '../motion';
import CustomInterestPanel from './CustomInterestPanel';

/* ── 我的兴趣(issue #23 第二项,弹窗改页面;样页 docs/design/dorami-interest-quiet.html)──
   定位(issue #27 分析):兴趣与合集是阅读偏好的两根正交轴——合集=看谁(源的成员关系,全站生效),
   兴趣=看什么(关注的规范标签;v3.56 issue #27 起屏蔽一极退役,兴趣只有关注:早报兴趣半 + 阅读器兴趣轴)。
   本页只回答两个问题:我能选什么、我选了什么。

   布局与早报页同构:左槽(源栏位)= 选择台账(目录跳转 scrollspy + 兴趣 n,行尾 × 就地移出);
   右幅(3/-1)= 三面标签目录,报头沿早报报头语法。64 张卡分三节散在一整幅里,滚到实体节时早看不见
   主题节选了什么——台账让「我选了什么」始终在视野里,这是左槽的真实功能。

   交互:整卡一击 = 关注(accent 描边高光,拍板去勾选框——勾选框让人错觉还要下一步),再击 = 取消
   (2026-09-14 拍板取消屏蔽:两态足以表达取向,负向维度的税每个新消费方都要交)。
   保存接口是整套替换并触发当日早报重编,逐点即存会点一下重编一次 → 草稿 + 显式保存:
   任何改动后面底浮出保存条,无改动面底干净。

   首登引导 = 同一页换报头与保存条(不锁页:视图轨照常可走,轨钮挂点直到完成或跳过);引导态每面先取
   热度前 12 个(目录本就按近 30 天热度排序),节尾「展开全部」。每卡「N 篇 / 30 天」= 目录接口现成的
   heat_30d:读者据此知道关注「化工 0 篇」等于没关注,也是 #27「命中 N 篇」扩展的落位。
   移动壳改行式:sticky 三段 seg 顶替目录跳转,台账折成页头下一行。
   页头:报头家族(见下方 kicker 处的规则注释)——目检曾一度改成发现页工具头,用户表态更喜欢衬线,
   于是把差异建立在规则上:「我的」页用报头,容器与目录页用工具头。

   目检返修(2026-09-06 拍板):①保存条取消,**点击即保存**——600ms 合并连点为一次 PUT(每次保存都触发
   当日早报重编,后端重编请求本就是 latest-wins 合并),失败回滚草稿并 Toast;台账头右侧一枚
   faint 小字「保存中… / 已保存」作唯一回执;引导态的「完成 / 稍后再说」挪到报头右侧(选了东西显
   「完成」,空着显「稍后再说」,两者都写 complete_onboarding,已选项一并保留)。②定位句收成一句
   「兴趣内容将在早报中优先呈现」,「去发现」链撤除(冗余、刻意)。③台账行:分面名右对齐,悬停同位置
   换成 ×,不再右留空槽。 */

// 分面只有名字(issue #291:原先每个分面名旁边跟一句「技术方向与长期议题」之类的副标签,下面的标签自己就是答案)
const KIND_META = {
  topic: { label: '主题' },
  industry: { label: '行业' },
  entity: { label: '实体' },
};
const KINDS = Object.keys(KIND_META);
const ENTITY_TYPE = { organization: '组织', product: '产品', model: '模型', project: '项目', protocol: '协议' };
const ONBOARDING_PREVIEW = 12;

const keyOf = (tag) => String(tag.id);

// 选择集:{ [tagId]: true },只有「选中 / 未选中」两态(v3.56 屏蔽退役后不再有立场)
function sameSelection(a, b) {
  const ka = Object.keys(a);
  const kb = Object.keys(b);
  if (ka.length !== kb.length) return false;
  return ka.every((k) => k in b);
}


function TagCard({ tag, selected = false, onToggle, compact = false }) {
  const cls = `${compact ? 'interest-mrow' : 'interest-card'} ${selected ? 'is-follow' : ''}`;
  const kindLabel = tag.kind === 'entity' ? ENTITY_TYPE[tag.entity_type] || '' : '';
  const handleKey = (event) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      onToggle(tag);
    }
  };
  if (compact) {
    return (
      <div className={cls} role="button" tabIndex={0} aria-pressed={selected} onClick={() => onToggle(tag)} onKeyDown={handleKey}>
        <span className="interest-mrow-body">
          <span className="interest-card-name">{tag.name_zh}</span>
          <span className="interest-card-desc">{tag.description}</span>
        </span>
      </div>
    );
  }
  return (
    <div className={cls} role="button" tabIndex={0} aria-pressed={selected} onClick={() => onToggle(tag)} onKeyDown={handleKey}>
      <span className="interest-card-name">{tag.name_zh}</span>
      <span className="interest-card-desc">{tag.description}</span>
      {kindLabel && (
        <span className="interest-card-foot">
          <span className="interest-card-kind">{kindLabel}</span>
        </span>
      )}
    </div>
  );
}

// 保存链放模块级(codex 检视 P2):离开页面时的卸载冲刷若仍在途、读者随即重开,新实例的
// 加载与保存都必须排在它之后——per-instance 的链跨不过重挂载,旧冲刷会后到覆盖新选择。

export default function InterestPage({
  mobile = false,
  guest = false,
  onboarding = false,
  // embedded(issue #27 三稿):作为发现页第三段「兴趣」的正文——不画报头与左槽台账,
  // 「我的兴趣」(口径:关注/兴趣统一叫兴趣,2026-09-10)改成目录之上的一行 chip;首登引导 = 顶部一条横幅(不锁页)
  embedded = false,
  // 发现页头部搜索框注入的检索词(v3.52.3):非 null 时嵌入态不画自己的搜索框,与源/合集两段同形
  externalQuery = null,
  onSaved,
  showToast,
  // 手机订阅 Tab 的兴趣段(issue #230 批 3a;样页「订阅 · 兴趣」):传了就把「我的兴趣」画成常开的分组卡——
  // 每行点了读它的条目流(onReadTag(tag)),行尾 × 移出;组首一行「全部兴趣内容」(onReadAll(n))读全站兴趣命中。
  // 不传(发现页的兴趣段)沿用折叠台账
  onReadTag = null,
  onReadAll = null,
}) {
  const [catalog, setCatalog] = useState(null);
  const [draft, setDraft] = useState({});
  const [saveState, setSaveState] = useState('idle'); // idle | saving | saved | error
  const [query, setQuery] = useState('');
  const [searchCatalog, setSearchCatalog] = useState(null);
  const [browseCursor, setBrowseCursor] = useState(0);
  const [browseBusy, setBrowseBusy] = useState(false);
  const browseRequest = useRef(null);
  const [searchBusy, setSearchBusy] = useState(false);
  const effectiveQuery = externalQuery != null ? externalQuery : query;
  const needle = effectiveQuery.trim();
  const queryRef = useRef(needle);
  useEffect(() => { queryRef.current = needle; }, [needle]);
  const [expanded, setExpanded] = useState({});
  const [error, setError] = useState('');
  const [reloadKey, setReloadKey] = useState(0);
  const [activeKind, setActiveKind] = useState('topic');
  const [picksOpen, setPicksOpen] = useState(false); // 移动壳台账折叠行
  const sheetRef = useRef(null);
  const sectionRefs = useRef({});
  // ── 点击即保存:草稿变化后 600ms 无新动作即 PUT;卸载时冲刷未发出的那一次 ──
  const savedRef = useRef({});      // 服务端已确认的选择集(失败回滚用)
  const draftRef = useRef(draft);   // 供 timer / 卸载冲刷读最新草稿
  const timerRef = useRef(null);
  // 保存串行化(codex 检视 P2):整套替换的 PUT 若并发,后发先至会被先发的旧集覆盖;
  // 所有保存排进一条 promise 链依次发出,并带单调序号——只有最新一次能改本地态,
  // 排队时已有更新一次在后面的过时保存直接跳过(最新那次带的是最新草稿)。
  const seqRef = useRef(0);
  const stateTimerRef = useRef(null);
  const onSavedRef = useRef(onSaved);
  const showToastRef = useRef(showToast);

  useEffect(() => {
    const controller = new AbortController();
    setCatalog(null);
    setBrowseCursor(0);
    setBrowseBusy(false);
    setError('');
    // 先等在途的保存(含上一实例的卸载冲刷)落定,再读服务端选择集——否则读到冲刷前的旧集
    flushPendingInterestSaves().then(() => Promise.all([
      fetchInterestCatalog({ signal: controller.signal }),
      fetchInterests({ signal: controller.signal }),
    ])).then(([catalogData, current]) => {
      // Preserve active selected tags independently of the currently loaded page.
      const chosen = (current.items || []).map(({ tag }) => tag)
        .filter((tag) => (tag.status == null || tag.status === 'active') && tag.user_selectable !== false);
      const knownItems = new Map((catalogData.items || []).map((tag) => [keyOf(tag), tag]));
      chosen.forEach((tag) => knownItems.set(keyOf(tag), tag));
      setCatalog({ ...catalogData, items: [...knownItems.values()] });
      setBrowseCursor(0); setBrowseBusy(false);
      // 只收目录里存在的标签(codex 检视 P2):被管理员下架/取消可选的旧选择目录不再返回,
      // 却仍在 /interests 里;带着它整套替换会被后端整次 400,读者什么都改不了。
      // 目录对已选标签「落榜仍保留」,故不在目录里的只可能是失效项,静默剔除。
      const known = new Set(chosen.map((tag) => keyOf(tag)));
      const next = {};
      (current.items || []).forEach(({ tag }) => {
        if (!known.has(keyOf(tag))) return;
        next[keyOf(tag)] = true;
      });
      setDraft(next);
      savedRef.current = next;
    }).catch((err) => {
      if (err.name !== 'AbortError') setError(err.message || '加载兴趣设置失败，请重试');
    });
    return () => { controller.abort(); browseRequest.current?.abort(); };
  }, [reloadKey]);

  useEffect(() => {
    if (!needle) { setSearchCatalog(null); setSearchBusy(false); return undefined; }
    const controller = new AbortController();
    setSearchBusy(true);
    setSearchCatalog(null);
    const timer = window.setTimeout(() => {
      fetchInterestCatalog({ q: needle, signal: controller.signal }).then((result) => {
        if (queryRef.current !== needle) return;
        setSearchCatalog(result);
        setCatalog((previous) => {
          if (!previous) return previous;
          const merged = new Map(previous.items.map((tag) => [keyOf(tag), tag]));
          result.items.forEach((tag) => merged.set(keyOf(tag), tag));
          return { ...previous, items: [...merged.values()] };
        });
      }).catch((err) => { if (err.name !== 'AbortError') showToastRef.current?.(err.message, 'error'); })
        .finally(() => { if (queryRef.current === needle) setSearchBusy(false); });
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [needle]);

  const loadMoreCatalog = async () => {
    if (browseBusy || browseCursor === null) return;
    const controller = new AbortController();
    browseRequest.current = controller;
    setBrowseBusy(true);
    try {
      const result = await fetchInterestCatalog({ browse: true, cursor: browseCursor, signal: controller.signal });
      if (controller.signal.aborted) return;
      setCatalog((previous) => {
        const merged = new Map((previous?.items || []).map((tag) => [keyOf(tag), tag]));
        result.items.forEach((tag) => merged.set(keyOf(tag), tag));
        const items = [...merged.values()];
        return { ...previous, items, facets: Object.fromEntries(KINDS.map((kind) => [kind, items.filter((tag) => tag.kind === kind)])) };
      });
      setBrowseCursor(result.next_cursor);
      setExpanded(Object.fromEntries(KINDS.map((kind) => [kind, true])));
    } catch (err) { if (err.name !== 'AbortError') showToastRef.current?.(err.message, 'error'); }
    finally { if (!controller.signal.aborted) setBrowseBusy(false); }
  };

  const loadMoreSearch = async () => {
    if (!searchCatalog?.next_cursor || searchBusy) return;
    setSearchBusy(true);
    const wanted = needle;
    try {
      const result = await fetchInterestCatalog({ q: wanted, cursor: searchCatalog.next_cursor });
      if (queryRef.current !== wanted) return;
      setSearchCatalog((previous) => {
        const items = [...previous.items, ...result.items];
        return { ...result, items, facets: Object.fromEntries(KINDS.map((kind) => [kind, items.filter((tag) => tag.kind === kind)])) };
      });
      setCatalog((previous) => {
        const merged = new Map(previous.items.map((tag) => [keyOf(tag), tag]));
        result.items.forEach((tag) => merged.set(keyOf(tag), tag));
        return { ...previous, items: [...merged.values()] };
      });
    } catch (err) { showToastRef.current?.(err.message, 'error'); }
    finally { if (queryRef.current === wanted) setSearchBusy(false); }
  };

  useEffect(() => { draftRef.current = draft; }, [draft]);
  useEffect(() => { onSavedRef.current = onSaved; showToastRef.current = showToast; }, [onSaved, showToast]);

  const picks = useMemo(() => {
    const follow = [];
    // 目录序(面 → 热度)而非点选序:台账是清单不是历史
    (catalog?.items || []).forEach((tag) => {
      if (draft[keyOf(tag)]) follow.push(tag);
    });
    return { follow };
  }, [catalog, draft]);

  const itemsOf = (selection) => Object.keys(selection).map((id) => ({ tag_id: Number(id) }));
  const performSave = async (seq, selection, { complete = false, toast = null }) => {
    const latest = () => seq === seqRef.current;
    // 过时的自动保存跳过(后面排着更新的一次);完成引导的那次不跳
    if (!complete && !latest()) return true;
    if (!complete && sameSelection(selection, savedRef.current)) return true;
    setSaveState('saving');
    window.clearTimeout(stateTimerRef.current);
    try {
      const saved = await saveInterests(itemsOf(selection), { completeOnboarding: complete });
      savedRef.current = selection;
      if (latest()) {
        setSaveState('saved');
        stateTimerRef.current = window.setTimeout(() => setSaveState('idle'), 2200);
      }
      if (toast) showToastRef.current?.(toast, 'success');
      // brief_rebuilt(issue #56):首登引导首次完成且选了兴趣时后端已就地重编今日早报,父级据此 Toast
      onSavedRef.current?.({ onboardingCompleted: complete, briefRebuildStatus: saved?.brief_rebuild_status ?? null });
      return true;
    } catch (err) {
      setSaveState('error');
      // 只在没有更新编辑在途时回滚草稿,否则会把用户后来的改动一起抹掉
      if (latest() && timerRef.current == null && sameSelection(draftRef.current, selection)) {
        setDraft(savedRef.current);
        showToastRef.current?.(err.message || '保存兴趣失败，已恢复上次保存的设置', 'error');
      } else {
        showToastRef.current?.(err.message || '保存兴趣失败', 'error');
      }
      return false;
    }
  };
  const commit = useCallback((selection, opts = {}) => {
    const seq = ++seqRef.current;
    return enqueueSave(() => performSave(seq, selection, opts));
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const scheduleSave = useCallback(() => {
    window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      commit(draftRef.current);
    }, 600);
  }, [commit]);
  useEffect(() => () => {
    // 卸载:未发出的合并保存立即发出(请求不随组件卸载取消)
    if (timerRef.current) {
      window.clearTimeout(timerRef.current);
      const selection = draftRef.current;
      // 排在在途保存之后发出,保持整套替换的先后序
      // 成功后照样通知父级(codex 检视 P2):改完兴趣 600ms 内就切去早报时,这是唯一发出的 PUT,
      // 不通知则 interestVersion 不推进,早报页会停在旧版不去轮询新编排的版本
      enqueueSave(() => {
        if (sameSelection(selection, savedRef.current)) return undefined;
        return saveInterests(itemsOf(selection), { completeOnboarding: false }).then(() => {
          savedRef.current = selection;
          onSavedRef.current?.({ onboardingCompleted: false });
        });
      }).catch((err) => {
        // 这是唯一发出的 PUT,失败不能静默——Toast 管道在父级,卸载后仍可用(codex 检视 P2)
        showToastRef.current?.(err?.message || '保存兴趣失败，最后的改动未能保存', 'error');
      });
    }
    window.clearTimeout(stateTimerRef.current);
  }, []);
  const setSelected = useCallback((tag, on) => {
    setDraft((prev) => {
      const next = { ...prev };
      if (on) next[keyOf(tag)] = true;
      else delete next[keyOf(tag)];
      return next;
    });
    scheduleSave();
  }, [scheduleSave]);
  // 一击:中立 → 关注;关注 → 中立。
  const toggleFollow = useCallback((tag) => {
    setSelected(tag, !draft[keyOf(tag)]);
  }, [draft, setSelected]);

  // 引导态:完成 / 稍后再说 都写 complete_onboarding,已选项一并保留
  const finishOnboarding = async () => {
    window.clearTimeout(timerRef.current); timerRef.current = null;
    const selection = draftRef.current;
    const empty = Object.keys(selection).length === 0;
    await commit(selection, { complete: true, toast: empty ? '已跳过，随时可从「兴趣」回来设置' : '兴趣已保存，今天的早报正在准备' });
  };

  // 目录跳转 + scrollspy:节头越过面顶 96px 即视为当前节
  const jumpTo = (kind) => {
    const el = sectionRefs.current[kind];
    const sheet = sheetRef.current;
    if (!el || !sheet) return;
    sheet.scrollTo({ top: el.offsetTop - 18, behavior: scrollBehavior() });
    setActiveKind(kind);
  };
  const handleSheetScroll = () => {
    const sheet = sheetRef.current;
    if (!sheet) return;
    let current = KINDS[0];
    KINDS.forEach((kind) => {
      const el = sectionRefs.current[kind];
      if (el && el.offsetTop - sheet.scrollTop <= 96) current = kind;
    });
    setActiveKind((prev) => (prev === current ? prev : current));
  };

  const facets = (needle ? searchCatalog?.facets : catalog?.facets) || {};
  const catalogCount = (kind) => {
    const visible = (facets[kind] || []).length;
    const total = !needle && catalog?.facet_stats?.[kind]?.eligible_count;
    return total > visible ? `${visible} / ${total}` : visible;
  };
  const customNode = <CustomInterestPanel guest={guest} onSaved={onSaved} showToast={showToast} />;
  const searchMoreNode = !needle ? (catalog && browseCursor !== null && <button type="button" className="interest-more"
    disabled={browseBusy} onClick={loadMoreCatalog}>{browseBusy ? '读取中…' : browseCursor === 0 ? '浏览全部兴趣' : '继续浏览兴趣'}</button>) : (searchBusy ? <div className="brief-state" role="status">搜索中…</div>
    : searchCatalog?.next_cursor && <button type="button" className="interest-more" onClick={loadMoreSearch}>加载更多</button>);
  const sectionOf = (kind) => {
    const all = facets[kind] || [];
    const filtered = all;
    const capped = onboarding && !needle && !expanded[kind] && filtered.length > ONBOARDING_PREVIEW;
    return { all, rows: capped ? filtered.slice(0, ONBOARDING_PREVIEW) : filtered, capped, filtered };
  };

  const loading = !catalog && !error;
  const stateNode = loading ? (
    <div className="brief-state" role="status"><Loader2 className="animate-spin" aria-hidden="true" />正在读取标签目录…</div>
  ) : error && !catalog ? (
    <div className="brief-state is-error" role="alert">
      <span>{error}</span>
      <button type="button" className="interest-btn" onClick={() => setReloadKey((v) => v + 1)}>重试</button>
    </div>
  ) : null;

  // 页头规则(2026-09-06 拍板):**「我的」页用报头,容器与目录页用工具头**——早报与兴趣都以读者本人为
  // 主语、同从视图轨下半区进入、同占源栏槽位 + 整幅右栏,共享等宽 kicker + 衬线标题的报头家族;
  // 文章/社交/发现是内容容器与站内目录,用 14/600 栏名工具头。差异是「不同类」而非「不一致」。
  const kicker = onboarding ? '初始设置' : KINDS.map((k) => KIND_META[k].label).join(' / ');
  // 定位句只在首登引导时出现(issue #291):原先常驻在报头——2026-09-06 目检拍过「收成一句」,这一次再收进引导里。
  const hint = onboarding ? '兴趣决定早报和阅读器优先呈现什么。' : '';
  const saveStateNode = saveState !== 'idle' && (
    <span className={`interest-save-state ${saveState === 'error' ? 'is-error' : ''}`} role="status" aria-live="polite">
      {saveState === 'saving' ? '保存中…' : saveState === 'saved' ? '已保存' : '保存失败'}
    </span>
  );
  const picksEmpty = picks.follow.length === 0;
  const onboardingBtn = onboarding && catalog && (
    <button type="button" className={`interest-btn ${picksEmpty ? '' : 'is-primary'}`} disabled={saveState === 'saving'} onClick={finishOnboarding}>
      {picksEmpty ? '稍后再说' : '完成'}
    </button>
  );

  const searchNode = (
    <label className="reader-disc-search interest-search">
      <Search aria-hidden="true" />
      <input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder="搜索标签"
        aria-label="搜索标签"
      />
      {query && <button type="button" className="interest-search-clear" aria-label="清空搜索" onClick={() => setQuery('')}><X aria-hidden="true" /></button>}
    </label>
  );

  const pickRow = (tag) => (
    <div key={keyOf(tag)} className="interest-pick">
      <span className="interest-pick-dot" aria-hidden="true" />
      <span className="interest-pick-name">{tag.name_zh}</span>
      <span className="interest-pick-end">
        <span className="interest-pick-facet" aria-hidden="true">{KIND_META[tag.kind]?.label}</span>
        <button type="button" className="interest-pick-x" aria-label={`移出 ${tag.name_zh}`} title="移出" onClick={() => setSelected(tag, false)}>×</button>
      </span>
    </div>
  );

  // 我的兴趣 chip 行(嵌入态顶替左槽台账):accent 实点,悬停浮出 ×;目录序排列
  const pickChip = (tag) => (
    <span key={keyOf(tag)} className="interest-chip">
      <span className="interest-chip-dot" aria-hidden="true" />
      <span className="interest-chip-name">{tag.name_zh}</span>
      <button type="button" className="interest-chip-x" aria-label={`移出 ${tag.name_zh}`} title="移出" onClick={() => setSelected(tag, false)}>×</button>
    </span>
  );
  const onboardingBanner = onboarding && catalog && (
    <div className="interest-onb" role="region" aria-label="初始设置">
      <div className="interest-onb-main">
        <p className="interest-onb-text">
          选几个<b>感兴趣的方向</b>，早报和阅读器会优先呈现相关内容。
        </p>
      </div>
      {onboardingBtn}
    </div>
  );
  const catalogSections = catalog && KINDS.map((kind) => {
    const sec = sectionOf(kind);
    if (needle && sec.filtered.length === 0) return null;
    return (
      <section key={kind} className="interest-sec" aria-label={KIND_META[kind].label} ref={(el) => { sectionRefs.current[kind] = el; }}>
        <div className="brief-sec-head">
          <span className="brief-sec-title">{KIND_META[kind].label}</span>
          <span className="brief-sec-count">{needle ? sec.filtered.length : catalogCount(kind)}</span>
          <span className="brief-sec-rule" />
        </div>
        <div className="interest-grid">
          {sec.rows.map((tag) => (
            <TagCard key={keyOf(tag)} tag={tag} selected={Boolean(draft[keyOf(tag)])} onToggle={toggleFollow} />
          ))}
        </div>
        {sec.capped && (
          <button type="button" className="interest-more" onClick={() => setExpanded((prev) => ({ ...prev, [kind]: true }))}>
            <ChevronDown aria-hidden="true" />展开全部 {sec.all.length} 个{KIND_META[kind].label}
          </button>
        )}
      </section>
    );
  });

  // ── 嵌入态(发现页第三段,桌面):横幅(引导) → 工具行(搜索 + 回执) → 我的关注 chip 行 → 三面目录 ──
  if (embedded && !mobile) {
    const anyMatchEmbed = KINDS.some((k) => sectionOf(k).filtered.length > 0);
    return (
      <div className="interest-embed" aria-label="我的兴趣">
        {onboardingBanner}
        {/* 搜索由发现页头部承担时(externalQuery 注入)不画工具行,「已保存」回执挪到 chip 行右端——
            回执只在保存前后短暂出现,独占一行会让版面上下跳 */}
        {externalQuery == null && (
          <div className="interest-embed-tools">
            {searchNode}
            {saveStateNode}
          </div>
        )}
        {/* 这一行常在:没选时只有行名(issue #291 删掉了「点击下方标签加入兴趣」)。保存回执住在行的右端,
            行不随有没有兴趣 / 有没有回执出现消失——否则下面的标签墙会上下跳(检视首轮 P2) */}
        {catalog && (
          <div className="interest-picks" aria-label="我的兴趣">
            <span className="interest-picks-label">我的兴趣</span>
            {picks.follow.map((t) => pickChip(t))}
            {externalQuery != null && saveStateNode}
          </div>
        )}
        {customNode}
        {stateNode}
        {catalogSections}
        {searchMoreNode}
        {catalog && needle && !searchBusy && !anyMatchEmbed && (
          <div className="brief-state">没有匹配「{effectiveQuery.trim()}」的标签</div>
        )}
      </div>
    );
  }

  // ── 移动壳:行式列表 + sticky seg + 折叠台账 + 贴底保存条 ──
  if (mobile) {
    const section = sectionOf(activeKind);
    const searching = Boolean(needle);
    const visibleKinds = searching ? KINDS.filter((k) => sectionOf(k).filtered.length > 0) : [activeKind];
    const readRows = embedded && onReadTag;
    // 分面分段(吸在页头下沿)+ 行式目录:两种手机档共用
    const catalogNode = (
      <>
        {catalog && !searching && (
          <div className="interest-mseg" role="tablist" aria-label="兴趣分面">
            {KINDS.map((kind) => (
              <button key={kind} type="button" role="tab" aria-selected={activeKind === kind} className={activeKind === kind ? 'is-on' : ''} onClick={() => setActiveKind(kind)}>
                {KIND_META[kind].label}<small>{catalogCount(kind)}</small>
              </button>
            ))}
          </div>
        )}
        <div className="interest-mlist">
          {!readRows && stateNode}
          {catalog && visibleKinds.map((kind) => {
            const sec = searching ? sectionOf(kind) : section;
            return (
              <div key={kind} className="interest-mgroup">
                {searching && <div className="brief-sec-head"><span className="brief-sec-title">{KIND_META[kind].label}</span><span className="brief-sec-count">{sec.filtered.length}</span><span className="brief-sec-rule" /></div>}
                {sec.rows.map((tag) => (
                  <TagCard key={keyOf(tag)} tag={tag} selected={Boolean(draft[keyOf(tag)])} onToggle={toggleFollow} compact />
                ))}
                {sec.capped && (
                  <button type="button" className="interest-more" onClick={() => setExpanded((prev) => ({ ...prev, [kind]: true }))}>
                    <ChevronDown aria-hidden="true" />展开全部 {sec.all.length} 个{KIND_META[kind].label}
                  </button>
                )}
              </div>
            );
          })}
          {catalog && searching && !searchBusy && visibleKinds.length === 0 && (
            <div className="brief-state">没有匹配「{effectiveQuery.trim()}」的标签</div>
          )}
        </div>
      </>
    );
    const catalogTotal = KINDS.reduce((sum, kind) => sum + (facets[kind] || []).length, 0);
    if (readRows) {
      return (
        <div className="interest-m is-embedded is-rows" aria-label="我的兴趣">
          {onboardingBanner}
          {stateNode}
          {catalog && (
            <section aria-label="我的兴趣">
              {picks.follow.length > 0 && (
              <>
              <p className="m-group-label">我的兴趣 · {picks.follow.length}</p>
              <div className="m-group">
                {picks.follow.length > 0 && onReadAll && (
                  <button type="button" className="m-row is-plain" onClick={() => onReadAll(picks.follow.length)}>
                    <Tags aria-hidden="true" />
                    <span className="m-row-label">全部兴趣内容</span>
                    <span className="m-row-meta">全站</span>
                    <span className="m-row-chev" aria-hidden="true"><ChevronRight /></span>
                  </button>
                )}
                {picks.follow.map((tag) => (
                  <div key={keyOf(tag)} className="m-int-row">
                    <button type="button" className="m-int-main" onClick={() => onReadTag(tag)}>
                      <span className="m-tagdot" aria-hidden="true" />
                      <span className="m-row-label">{tag.name_zh}</span>
                      <span className="m-row-meta">{KIND_META[tag.kind]?.label}</span>
                    </button>
                    <button type="button" className="m-int-x" aria-label={`移出 ${tag.name_zh}`} onClick={() => setSelected(tag, false)}>
                      <X aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>
              </>
              )}
              {/* 保存回执住在这一行的右端:这一行常在,回执出现消失不挤动列表(检视首轮 P2) */}
              <p className="m-group-label m-int-total">全部标签 · {catalogTotal}{saveStateNode}</p>
              {searchNode}
            </section>
          )}
          {customNode}
          {catalogNode}
          {searchMoreNode}
        </div>
      );
    }
    return (
      <div className={`interest-m ${embedded ? 'is-embedded' : ''}`} aria-label="我的兴趣">
        <div className="interest-m-head">
          {embedded ? onboardingBanner : (
            <>
              <div className="brief-mast-kicker">{kicker}</div>
              {hint && <p className="brief-mast-sub">{hint}</p>}
            </>
          )}
          {/* 发现页头部已承担搜索(externalQuery 注入)时不画本地搜索框——否则两框并存且下框失效(codex P2) */}
          {externalQuery == null && searchNode}
          {catalog && (
            <div className="interest-m-row">
              {/* 没选兴趣时没有可展开的内容:钮禁用、不画箭头(检视首轮 P3) */}
              <button type="button" className="interest-mpicks" aria-expanded={picksOpen && !picksEmpty} disabled={picksEmpty} onClick={() => setPicksOpen((v) => !v)}>
                兴趣 <b>{picks.follow.length}</b>
                {!picksEmpty && <ChevronDown aria-hidden="true" />}
              </button>
              {saveStateNode}
              <span className="interest-m-sp" />
              {!embedded && onboardingBtn}
            </div>
          )}
          {picksOpen && catalog && picks.follow.length > 0 && (
            <div className="interest-mpicks-list">
              {picks.follow.map((t) => pickRow(t))}
            </div>
          )}
        </div>
        {customNode}
        {catalogNode}
        {searchMoreNode}
      </div>
    );
  }

  // ── 桌面:左槽台账 + 右幅目录面 ──
  const anyMatch = KINDS.some((k) => sectionOf(k).filtered.length > 0);
  return (
    <>
      <aside className="reader-col interest-ledger" aria-label="我的选择">
        <div className="reader-src-head interest-ledger-head"><span className="reader-src-title">我的兴趣</span>{saveStateNode}</div>
        <div className="interest-ledger-scroll">
          <div className="reader-src-label">目录</div>
          {KINDS.map((kind) => (
            <button key={kind} type="button" className={`interest-jump ${activeKind === kind ? 'is-on' : ''}`} aria-pressed={activeKind === kind} onClick={() => jumpTo(kind)}>
              <span className="interest-jump-name">{KIND_META[kind].label}</span>
              <span className="interest-jump-n">{catalogCount(kind) || ''}</span>
            </button>
          ))}
          {catalog && (
            <>
              <div className="reader-src-label">兴趣<b>{picks.follow.length}</b></div>
              {picks.follow.map((t) => pickRow(t))}
            </>
          )}
        </div>
      </aside>
      <section className="interest-sheet" aria-label="我的兴趣">
        <div className="interest-body" ref={sheetRef} onScroll={handleSheetScroll}>
        <div className="interest-body-inner">
          <header className="brief-mast">
            <div className="brief-mast-main">
              <div className="brief-mast-kicker">{kicker}</div>
              <h1 className="brief-mast-title">我的兴趣</h1>
              {hint && <p className="brief-mast-sub">{hint}</p>}
            </div>
            <div className="interest-mast-actions">{searchNode}{onboardingBtn}</div>
          </header>
          {customNode}
          {stateNode}
          {searchMoreNode}
          {catalog && KINDS.map((kind) => {
            const sec = sectionOf(kind);
            if (needle && sec.filtered.length === 0) return null;
            return (
              <section key={kind} className="interest-sec" aria-label={KIND_META[kind].label} ref={(el) => { sectionRefs.current[kind] = el; }}>
                <div className="brief-sec-head">
                  <span className="brief-sec-title">{KIND_META[kind].label}</span>
                  <span className="brief-sec-count">{needle ? sec.filtered.length : catalogCount(kind)}</span>
                  <span className="brief-sec-rule" />
                </div>
                <div className="interest-grid">
                  {sec.rows.map((tag) => (
                    <TagCard key={keyOf(tag)} tag={tag} selected={Boolean(draft[keyOf(tag)])} onToggle={toggleFollow} />
                  ))}
                </div>
                {sec.capped && (
                  <button type="button" className="interest-more" onClick={() => setExpanded((prev) => ({ ...prev, [kind]: true }))}>
                    <ChevronDown aria-hidden="true" />展开全部 {sec.all.length} 个{KIND_META[kind].label}
                  </button>
                )}
              </section>
            );
          })}
          {catalog && needle && !searchBusy && !anyMatch && (
            <div className="brief-state">没有匹配「{effectiveQuery.trim()}」的标签</div>
          )}
        </div>
        </div>
      </section>
    </>
  );
}

