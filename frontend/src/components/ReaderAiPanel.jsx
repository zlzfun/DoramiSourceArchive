import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  Loader2,
  Sparkles,
  Send,
  X,
  Maximize2,
  Minimize2,
  SquarePen,
} from 'lucide-react';
import ReaderMarkdown from './ReaderMarkdown';
import QaReferenceContext from './QaReferenceContext';
import { loadReaderMarkdownView } from '../utils/readerMarkdownLoader';
import { askReaderAi, fetchAskProgress } from '../api';
import { displayTitle } from '../utils/titleDisplay';
import { useTitlePreference } from '../hooks/useTitlePreference';
import { podcastOf } from '../utils/podcast';
import { qaBasisLabel, qaEvidence, qaExcerptPreview, qaHistory, qaReferenceGroups } from '../utils/qaEvidence';
import { focusQuestionOnce, haloQaButton, revealOnce } from '../utils/qaMotion';
import { motionIntent } from '../utils/readerMotion';

// 阅读器 AI 问答浮层(v3.32 方案 A 重设计,样页 docs/design/dorami-ask-quiet.html):
// 常态收起于右下角 FAB,点击展开。读者问句保留右缘 wash 胶囊,哆啦美的回答**去框化**
// (无框全宽正文块 + 行首星标身份行);回答里的 [n] 行内引用 chip 与末尾出处列表
// 可点站内跳转(onOpenArticle,与 v3.25 深链落地同路);范围控件为 composer 内 seg;
// 空态给建议问题;等待态按检索管线阶段轮询呈现(流式输出挂 backlog)。
// 自持全部问答态,仅从父组件读 aiEnabled、activeArticle、showToast、onOpenArticle。

// 行内引用标记 → 链接形(#dorami-cite-n),由 ReaderMarkdown 的 citations 扩展点渲染成
// chip。行内标记是「尽力而为」:模型漏标只是少行内锚;越界序号剥除(幻觉编号不产生
// 死链);末尾出处列表由前端据 sources 确定性渲染,保底必有。
function withCitationLinks(text, count) {
  if (!count) return text || '';
  return (text || '').replace(/\[(\d{1,2})\](?!\()/g, (marker, digits) => {
    const n = Number(digits);
    return n >= 1 && n <= count ? `[${n}](#dorami-cite-${n})` : '';
  });
}

// 客户端进度标识(后端按它登记阶段进度;字符集须过 _valid_ask_id:字母数字 - _)
function genAskId() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `ask-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

// 空态建议问题池(按范围;每次露出 3 条,定时轮动、悬停暂停、点击填入输入框)
const SUGGEST_POOL = {
  article: [
    '三句话总结这篇文章',
    '这篇文章的关键结论是什么?',
    '用大白话解释这篇文章在说什么',
    '文中提到了哪些关键数据?',
    '这篇文章有什么值得商榷的地方?',
    '这对行业意味着什么?',
  ],
  podcast: [
    '本期最重要的主张是什么？哪些原话支持它？',
    '嘉宾的结论依赖哪些前提？节目有没有讨论反例？',
    '哪些是节目给出的事实，哪些是嘉宾的推断？请引用依据。',
    '本期的两个主要观点是否存在张力？如何理解？',
    '节目中的案例能支持多大范围的结论？有哪些局限？',
    '围绕核心问题，节目还缺少哪些证据？请区分原话与分析。',
  ],
  subscription: [
    '最近有哪些值得关注的进展?',
    '过去一周有什么大事?',
    '最近有什么新模型发布?',
    '哪些公司最近有大动作?',
    '开源社区最近有什么新东西?',
    '帮我盘点一下最近的重要发布',
  ],
};

const SUGGEST_VISIBLE = 3;
// 轮换节奏(目检三轮定稿):间隔 4.5s、淡出/浮现拉长到 ~1.2s 且位移加大——
// 换得更勤,而"换"本身是舒缓明显的慢动作。淡出相须覆盖 1200ms 过渡 + 逐行 120ms 错落。
const SUGGEST_ROTATE_MS = 4500;
const SUGGEST_FADE_MS = 1500;

// 建议问题轮动(v3.32.1 目检返修):居中无框、引号包裹,整组「浮现-消失」两相轮换;
// 悬停暂停(让用户来得及点),随机起点避免每次都同一批。
function SuggestRotator({ scope, onPick }) {
  const pool = SUGGEST_POOL[scope] || SUGGEST_POOL.subscription;
  const [offset, setOffset] = useState(() => Math.floor(Math.random() * pool.length));
  const [leaving, setLeaving] = useState(false);
  // 轮换过了没有(issue #301 第五批):桌面读者面上,面板打开、切范围时这三行直接在(面板自己有入场,不叠第二层),
  // 只有定时轮换换上来的才以浮现相进场(样式表按 is-rotated 判)
  const [rotated, setRotated] = useState(false);
  const hoverRef = useRef(false);

  useEffect(() => {
    // 切范围换池:重掷起点,直接以浮现相进场
    setOffset(Math.floor(Math.random() * pool.length));
    setLeaving(false);
    setRotated(false);
  }, [pool]);

  useEffect(() => {
    let swap = 0;   // 淡出之后换词的那一下;切范围、卸载时一并清掉——否则旧范围留下的这一下会去推新范围的起点,还把它标成「轮换过」
    const timer = setInterval(() => {
      if (hoverRef.current) return;
      setLeaving(true);
      swap = window.setTimeout(() => {
        swap = 0;
        setOffset((prev) => (prev + SUGGEST_VISIBLE) % pool.length);
        setLeaving(false);
        setRotated(true);
      }, SUGGEST_FADE_MS);
    }, SUGGEST_ROTATE_MS);
    return () => {
      clearInterval(timer);
      if (swap) window.clearTimeout(swap);
    };
  }, [pool]);

  const visible = Array.from({ length: SUGGEST_VISIBLE }, (_, i) => pool[(offset + i) % pool.length]);
  return (
    <div
      className={`reader-ai-suggest ${leaving ? 'is-leaving' : ''} ${rotated ? 'is-rotated' : ''}`}
      onMouseEnter={() => { hoverRef.current = true; }}
      onMouseLeave={() => { hoverRef.current = false; }}
    >
      {visible.map((text, i) => (
        <button
          key={text}
          type="button"
          className="reader-ai-suggest-btn"
          style={{ '--sg-delay': `${i * 120}ms`, animationDelay: `${i * 120}ms` }}
          onClick={() => onPick(text)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}

// 检索型 scope 的阶段清单(与后端 reader_search 的 progress 上报对齐)。
// 清单是**动态的**(v3.32 二轮返修):只画实际上报过的阶段——闲聊/对话元问题
// 后端不检索(plan 后直达 answer),等待态就只有「理解问题 → 组织回答」两行,
// 不再按部就班走完四步。done 文案吸收下一阶段 detail 里的计数(阶段跃迁时
// 才知道上一步的产出);中间阶段若因轮询间隔被跳过,直接不画(诚实呈现)。
const SEARCH_STAGE_ORDER = ['plan', 'search', 'select', 'answer'];
const SEARCH_STAGE_TEXT = {
  plan: {
    doing: '正在理解问题…',
    done: (by) => {
      if (by.search?.temporal) return '已理解(浏览最新内容)';
      if (by.search) return `已规划检索${by.search.keywords ? `(${by.search.keywords} 组关键词)` : ''}`;
      return '已理解(无需检索资料)';
    },
  },
  search: {
    doing: '正在检索内容…',
    done: (by) => `已完成检索${by.select?.candidates ? `(${by.select.candidates} 条候选)` : ''}`,
  },
  select: {
    doing: '正在挑选相关内容…',
    done: (by) => (by.answer?.articles ? `已选出 ${by.answer.articles} 条资料` : '已挑选相关内容'),
  },
  answer: { doing: '正在组织回答…', done: () => '回答完成' },
};

// 等待态:检索型 scope 画动态阶段清单,显式名单 scope(article/articles)只有作答一步
function PendingBlock({ turn, scope, progress, podcast }) {
  // 提问发出的那一刻:问句由虚到实(issue #301 第五批)。只演一次——面板收起再打开,等待中的这一轮重新挂载不重演
  const waitRef = useRef(null);
  useLayoutEffect(() => { focusQuestionOnce(turn, waitRef.current?.previousElementSibling); }, [turn]);
  if (scope !== 'subscription' && scope !== 'all') {
    return (
      <div className="reader-ai-wait" ref={waitRef}>
        <div className="reader-ai-wait-row is-active"><span className="reader-ai-wait-dot" />{podcast ? '正在查阅本期播客资料并组织回答…' : '正在阅读文章并组织回答…'}</div>
      </div>
    );
  }
  const seen = progress?.seen?.length ? progress.seen : ['plan'];
  const ordered = SEARCH_STAGE_ORDER.filter((s) => seen.includes(s));
  const by = progress?.byStage || {};
  const current = ordered[ordered.length - 1];
  return (
    <div className="reader-ai-wait" ref={waitRef}>
      {ordered.map((stage) => {
        const active = stage === current;
        const text = SEARCH_STAGE_TEXT[stage];
        return (
          <div key={stage} className={`reader-ai-wait-row ${active ? 'is-active' : 'is-done'}`}>
            <span className="reader-ai-wait-dot" />{active ? text.doing : text.done(by)}
          </div>
        );
      })}
    </div>
  );
}

function EvidenceExcerpt({ item }) {
  const [expanded, setExpanded] = useState(false);
  const preview = qaExcerptPreview(item.text, 240);
  return (
    <>
      <blockquote>{expanded ? item.text : preview.text}</blockquote>
      {preview.truncated && (
        <button type="button" className="reader-ai-evidence-toggle tiny-meta" aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}>
          {expanded ? '收起原文' : '预览未显示全部，展开余下原文'}
        </button>
      )}
    </>
  );
}

function SourceEvidence({ source, initiallyOpen = false }) {
  const evidence = qaEvidence(source);
  const basis = qaBasisLabel(source);
  if (!evidence.length) {
    return basis ? <div className="reader-ai-evidence-basis tiny-meta">依据：{basis}</div> : null;
  }
  return (
    <details className="reader-ai-evidence" open={initiallyOpen || undefined}>
      <summary className="tiny-meta">查看参考原文{basis ? `（${basis}）` : ''}</summary>
      {evidence.map((item, index) => (
        <div className="reader-ai-evidence-item" key={index}>
          <div className="tiny-meta">{item.label}{evidence.length > 1 ? ` · 片段 ${index + 1}` : ''}</div>
          <EvidenceExcerpt item={item} />
        </div>
      ))}
      <QaReferenceContext source={source} />
    </details>
  );
}

// 单轮回答:去框正文 + 行内引用 + 末尾出处列表(sources 确定性渲染)。
// 引用与补充参考分开呈现；未引用来源仍可展开，不能假装支持了答案。
function NarrowQuestion({ turn, onPick, disabled }) {
  return <details className="reader-ai-narrow">
    <summary className="tiny-meta">缩小问题</summary>
    {(turn.refinementQuestions || []).map((question) => <button type="button" className="reader-ai-narrow-option" key={question}
      disabled={disabled} onClick={() => onPick(turn, question)}>{question}</button>)}
    <button type="button" className="reader-ai-evidence-toggle tiny-meta" disabled={disabled} onClick={() => onPick(turn, turn.q)}>编辑原问题</button>
  </details>;
}

function AnswerBlock({ turn, onOpenRef, onNarrow, disabled }) {
  // 引用标题随「优先显示中文」(issue #218):出处带 title_zh 时按偏好选,缺字段即原题
  const { preferChinese } = useTitlePreference();
  const sources = useMemo(() => turn.sources || [], [turn.sources]);
  const markdown = useMemo(() => withCitationLinks(turn.a, sources.length), [turn.a, sources.length]);
  const citations = useMemo(() => {
    if (!sources.length) return null;
    return {
      titleFor: (n) => displayTitle(sources[n - 1], preferChinese, ''),
      onCite: (n) => onOpenRef(sources[n - 1]),
    };
  }, [sources, onOpenRef, preferChinese]);
  const listed = useMemo(() => qaReferenceGroups(turn.a, sources), [turn.a, sources]);
  // 回答到达(issue #301 第五批):各段依次由虚到实,引用角标依次亮。只在这一轮刚到的那一次演(turn.fresh + 一次性标记)
  const blockRef = useRef(null);
  useLayoutEffect(() => { revealOnce(turn, blockRef.current); }, [turn]);
  const referenceRow = ({ source: s, num }, index, preview = false) => (
    <div key={num}>
      <button type="button" className="reader-ai-ref-row" onClick={() => onOpenRef(s)}
        title={s.id ? '在阅读器中打开' : '打开原文'}>
        <span className="reader-ai-ref-num">{num}</span>
        <span className="reader-ai-ref-title">{displayTitle(s, preferChinese, '') || s.source_id}</span>
        <span className="reader-ai-ref-meta">
          {[s.source_name, (s.publish_date || '').slice(5)].filter(Boolean).join(' · ')}
        </span>
      </button>
      <SourceEvidence source={s} initiallyOpen={preview && index === 0} />
    </div>
  );
  return (
    <div className="reader-ai-a" ref={blockRef}>
      <div className="reader-ai-a-id"><Sparkles className="h-3 w-3" /> <span className="ai-grad-text">哆啦美</span></div>
      <div className="reader-ai-a-body markdown-body">
        <ReaderMarkdown citations={citations}>{markdown}</ReaderMarkdown>
      </div>
      {listed.primary.length > 0 && (
        <div className="reader-ai-refs">
          <div className="reader-ai-refs-label">{listed.cited ? '本次回答引用' : '可查看的参考资料'}</div>
          {turn.answerMode === 'partial' && <p className="tiny-meta">有些问题暂无法确认，可展开原文对照。</p>}
          {listed.primary.map((row, index) => referenceRow(row, index, turn.answerMode === 'references_only'))}
          {listed.more.length > 0 && (
            <details className="reader-ai-more-refs">
              <summary className="tiny-meta">更多参考（{listed.more.length}）</summary>
              {listed.more.map((row, index) => referenceRow(row, index))}
            </details>
          )}
        </div>
      )}
      {['partial', 'references_only'].includes(turn.answerMode) && <NarrowQuestion turn={turn} onPick={onNarrow} disabled={disabled} />}
    </div>
  );
}

// guest(issue #213):检索范围说「默认订阅」;当天试用用完(429 guest_quota_exhausted)时这一问下面给一行
// 说明 +「登录后继续使用」(api.js 同时已弹登录提示,这里是关掉提示后仍看得见的入口)。
// openSignal / onOpenChange(issue #279 第四批):入口从右下浮钮挪进导轨——导轨上的「问答」钮每点一次 openSignal 加一,
// 面板据此开合;开合状态经 onOpenChange 回给导轨画选中态。
export default function ReaderAiPanel({ aiEnabled, activeArticle, showToast, onOpenArticle, guest = false, onGuestLogin = null, openSignal = 0, onOpenChange = null }) {
  const activePodcast = Boolean(podcastOf(activeArticle));
  const [aiPanelOpen, setAiPanelOpen] = useState(false);
  const [aiPanelClosing, setAiPanelClosing] = useState(false);
  const [aiPanelLarge, setAiPanelLarge] = useState(() => localStorage.getItem('dorami_reader_ai_panel_large') === '1');
  const [qaScope, setQaScope] = useState('article');             // article | subscription(前端两档;后端另有 articles/all)
  const [qaInput, setQaInput] = useState('');
  const [qaFreshQuestion, setQaFreshQuestion] = useState(false);
  const [qaThread, setQaThread] = useState([]);                  // {q, a, sources, error, pending, scope}
  const [qaLoading, setQaLoading] = useState(false);
  const [qaProgress, setQaProgress] = useState(null);            // {stage, byStage} 阶段化等待态
  const inputRef = useRef(null);
  const threadRef = useRef(null);
  const pollRef = useRef(null);
  // 输入法组字态:composition 事件对 + isComposing + keyCode 229 三重判据——
  // Safari 在 compositionend 之后才派发确认回车(此刻 isComposing 已假),
  // 部分输入法的确认回车只带 keyCode 229;单一判据在跨浏览器下都有漏网。
  const composingRef = useRef(false);

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);
  useEffect(() => stopPolling, [stopPolling]); // 卸载时清轮询

  // 引用跳转:有 id 走站内(深链落地同路,切作用域+选中一次完成),否则退外链
  // 从引用打开站内文章:面板退场(issue #301 对拍补差,样页「合并时定的几处」)——工作区正被面板压着暗,人要去读那一篇了。
  // 对话留着,再点导轨的问答钮就回来。原文链接是在新标签页开的,面板不动。
  const closeForRef = useRef(null);
  const handleOpenRef = useCallback((source) => {
    if (!source) return;
    if (source.id && onOpenArticle) {
      onOpenArticle(source.id);
      closeForRef.current?.();
      return;
    }
    if (source.source_url) window.open(source.source_url, '_blank', 'noopener');
  }, [onOpenArticle]);

  const handleNarrow = useCallback((turn, question) => {
    if (qaLoading) return;
    if (qaInput.trim()) { showToast('输入框中已有草稿，请先发送或清空', 'info'); return; }
    if (turn.scope === 'article' && turn.articleId !== activeArticle?.id) {
      showToast('请先打开这轮问答的原文，再缩小问题', 'info');
      return;
    }
    setQaScope(turn.scope);
    setQaInput(question);
    setQaFreshQuestion(true);
    inputRef.current?.focus();
  }, [qaInput, qaLoading, activeArticle, showToast]);

  // ── 问答(基于本文 / 基于我的订阅) ──
  const handleAsk = useCallback(async () => {
    const q = qaInput.trim();
    if (!q || qaLoading) return;
    const scope = qaScope;
    const articleId = activeArticle?.id || null;
    if (scope === 'article' && !articleId) { showToast('请先从中间选择一篇文章', 'error'); return; }
    // 多轮:把此前已完成的问答展开成 user/assistant 历史(不含本轮,未完成/出错的轮次跳过)
    const historyReset = qaFreshQuestion;
    const history = historyReset ? [] : qaHistory(qaThread);
    const askId = genAskId();
    setQaLoading(true);
    setQaProgress(null);
    setSweepSeq((n) => n + 1);   // 提问时极光再绕边一圈
    setQaThread((prev) => [...prev, { q, a: null, sources: [], pending: true, scope, historyReset, podcast: activePodcast }]);
    setQaInput('');
    setQaFreshQuestion(false);
    // 阶段化等待态:检索型 scope 轮询后端进度(显式名单只有作答一步,不轮询)
    if (scope === 'subscription') {
      pollRef.current = setInterval(async () => {
        try {
          const p = await fetchAskProgress(askId);
          if (p?.stage) {
            // 阶段历史采信服务端全量累积(stages)——瞬时阶段(search 只存活几毫秒)
            // 轮询采样必漏,靠采样拼历史会把「没轮询到」误判成「没发生」
            const stages = p.stages?.length ? p.stages : [{ stage: p.stage, detail: p.detail }];
            setQaProgress({
              stage: p.stage,
              byStage: Object.fromEntries(stages.map((s) => [s.stage, s.detail || {}])),
              seen: stages.map((s) => s.stage),
            });
          }
        } catch { /* 进度是观测面,失败静默 */ }
      }, 600);
    }
    try {
      const [data] = await Promise.all([
        askReaderAi({ question: q, scope, articleId, history, askId }),
        loadReaderMarkdownView().catch(() => null),
      ]);
      setQaThread((prev) => prev.map((m, i) => (
        i === prev.length - 1 ? { q, a: data.answer, sources: data.sources || [], answerMode: data.answer_mode,
          refinementQuestions: data.refinement_questions || [], scope, articleId, historyReset, fresh: true } : m
      )));
    } catch (error) {
      setQaThread((prev) => prev.map((m, i) => (
        i === prev.length - 1 ? { q, a: null, error: error.message || '提问失败，请稍后重试', errorCode: error.code || '',
          canRefine: error.status >= 500 || error.status === 409, scope, articleId, historyReset } : m
      )));
    } finally {
      stopPolling();
      setQaProgress(null);
      setQaLoading(false);
    }
  }, [qaInput, qaLoading, qaScope, qaThread, qaFreshQuestion, activeArticle, activePodcast, showToast, stopPolling]);

  // 发起新对话:清空多轮历史与输入(切换范围/点「新对话」时调用)
  const resetConversation = useCallback(() => {
    setQaThread([]);
    setQaInput('');
    setQaFreshQuestion(false);
  }, []);

  const switchScope = useCallback((next) => {
    if (next === qaScope) return;
    if (next === 'article' && !activeArticle) return;
    setQaScope(next);
    resetConversation();
  }, [qaScope, activeArticle, resetConversation]);

  // 未选中文章时「基于本文」无对应文章 → 自动回落到「基于我的订阅」(该项始终成立)
  useEffect(() => {
    if (!activeArticle && qaScope === 'article') setQaScope('subscription');
  }, [activeArticle, qaScope]);

  // 新增轮次/回答落地/阶段推进时,线程滚到底(让最新内容始终可见)
  useEffect(() => {
    const el = threadRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [qaThread, qaProgress]);

  // 关闭面板:先播放退场动画,动画结束再卸载(与 CSS .is-closing 的 200ms 对齐);
  // 函数式 set 防重入——点外关闭与关闭钮可能连发,重复 setTimeout 会闪帧
  const closeTimerRef = useRef(0);
  const [sweepSeq, setSweepSeq] = useState(0);
  // 这一次开 / 合是不是键盘触发的(键盘触发的不动)。记在面板自己身上,不在样式里看 <html data-input>:
  // 面板开着的时候人换了输入方式,动画名跟着变,入场会被重播一遍
  const [aiPanelStill, setAiPanelStill] = useState(false);
  const [auroraQuiet, setAuroraQuiet] = useState(false);
  const closingRef = useRef(false);   // 已经在收起:后面再来的收起不算,也不改这一次收起的方式(否则已经隐去的面板会闪回来)
  const closeAiPanel = useCallback(() => {
    if (closingRef.current) return;
    closingRef.current = true;
    const still = motionIntent() === 'key';
    setAiPanelStill(still);
    // 键盘收起(关闭钮、从引用回车打开文章)时焦点还在面板里:面板一卸载焦点就掉到文档上。还给导轨上的问答钮——它是面板的来处,再按一次回车就回来
    if (still && document.activeElement?.closest?.('.reader-ai-panel')) document.querySelector('.reader-shell .reader-vrail .reader-vrail-qa')?.focus();
    setAiPanelClosing((closing) => {
      if (closing) return closing;
      closeTimerRef.current = window.setTimeout(() => {
        closeTimerRef.current = 0;
        closingRef.current = false;
        setAiPanelOpen(false);
        setAiPanelClosing(false);
      }, 200);
      return true;
    });
  }, []);
  // 收起动画进行中又要打开:取消这次收起,面板留在打开态(否则这一下点击被防重入吞掉,导轨钮却已经显示未选中)
  const openAiPanel = useCallback(() => {
    if (closeTimerRef.current) { window.clearTimeout(closeTimerRef.current); closeTimerRef.current = 0; }
    setAiPanelClosing(false);
    closingRef.current = false;
    const still = motionIntent() === 'key';
    setAiPanelStill(still);
    setAuroraQuiet(still);   // 打开的那一圈演不演,只看打开那一下(之后怎么收起与它无关)
    setSweepSeq(0);   // 打开时的那一圈不算「提问」
    setAiPanelOpen(true);
    if (!still) haloQaButton();   // 导轨上的问答钮泛一次光晕:面板的来处
  }, []);
  useEffect(() => () => { if (closeTimerRef.current) window.clearTimeout(closeTimerRef.current); }, []);
  useEffect(() => { closeForRef.current = closeAiPanel; }, [closeAiPanel]);

  // 导轨上的「问答」钮:点一次开,再点一次收(首次渲染不算一次点击)
  const seenSignal = useRef(openSignal);
  const panelShownRef = useRef(false);   // 开着且不在收起动画里
  useEffect(() => { panelShownRef.current = aiPanelOpen && !aiPanelClosing; }, [aiPanelOpen, aiPanelClosing]);
  useEffect(() => {
    if (seenSignal.current === openSignal) return;
    seenSignal.current = openSignal;
    if (panelShownRef.current) closeAiPanel(); else openAiPanel();
  }, [openSignal, closeAiPanel, openAiPanel]);
  useEffect(() => { onOpenChange?.(aiPanelOpen && !aiPanelClosing); }, [aiPanelOpen, aiPanelClosing, onOpenChange]);

  // 点击面板外任意处自动收起(目检拍板);正文图灯箱是 body 级 portal,点它不算「外」;
  // 叠在上面的弹窗同理(游客额度用尽时弹的登录提示,issue #213):关掉提示后面板与那行说明仍在
  const panelRef = useRef(null);
  useEffect(() => {
    if (!aiPanelOpen) return undefined;
    // 回答用的 Markdown 渲染器按需加载(issue #230 M-14):面板一打开就拉,等读者打完问题早已就绪
    loadReaderMarkdownView().catch(() => {});
    const onPointerDown = (e) => {
      // 导轨上的问答钮自己负责开合:这里再收一次,紧跟着的 click 会把面板又打开
      if (e.target.closest?.('.reader-lightbox, [data-modal-layer], .reader-vrail-qa')) return;
      if (panelRef.current && !panelRef.current.contains(e.target)) closeAiPanel();
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [aiPanelOpen, closeAiPanel]);

  if (!aiEnabled) return null;

  return (
    <>
      {/* 压暗(issue #301 第五批):面板开着时工作区退后一步;不拦点击(点面板外任意处本来就是收起) */}
      {aiPanelOpen && <i className={`reader-ai-scrim ${aiPanelClosing ? 'is-off' : ''} ${aiPanelStill ? 'is-still' : ''}`} aria-hidden="true" />}
      {aiPanelOpen && (
        <aside ref={panelRef} className={`reader-ai-panel ${aiPanelLarge ? 'is-large' : ''} ${aiPanelClosing ? 'is-closing' : ''} ${aiPanelStill ? 'is-still' : ''}`} role="dialog" aria-label="问问哆啦美">
          {/* 极光沿边一圈(issue #301 第五批):面板打开时一次,每次提问再一次——按序号重挂载来重播 */}
          <i className={`reader-ai-aurora ${sweepSeq > 0 ? 'is-ask' : auroraQuiet ? 'is-quiet' : ''}`} key={sweepSeq} aria-hidden="true" />
          <header className="reader-ai-head">
            <span className="reader-ai-title">
              <Sparkles className="h-4 w-4" /> 问问哆啦美
            </span>
            <div className="reader-ai-head-actions">
              <button
                type="button"
                className="reader-ai-head-btn"
                onClick={resetConversation}
                disabled={qaThread.length === 0}
                aria-label="新对话"
                title="新对话"
              >
                <SquarePen className="h-4 w-4" />
              </button>
              <button
                type="button"
                className="reader-ai-head-btn"
                onClick={() => setAiPanelLarge((prev) => {
                  const next = !prev;
                  localStorage.setItem('dorami_reader_ai_panel_large', next ? '1' : '0');
                  return next;
                })}
                aria-label={aiPanelLarge ? '还原大小' : '放大'}
                title={aiPanelLarge ? '还原大小' : '放大'}
              >
                {aiPanelLarge ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
              </button>
              <button
                type="button"
                className="reader-ai-head-btn"
                onClick={closeAiPanel}
                aria-label="收起"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          </header>

          <div className="reader-ai-thread" ref={threadRef}>
            {qaThread.length === 0 && (
              <div className="reader-ai-empty">
                <Sparkles className="h-5 w-5" />
                <SuggestRotator
                  scope={qaScope === 'article' && activePodcast ? 'podcast' : qaScope}
                  onPick={(text) => {
                    setQaInput(text);
                    inputRef.current?.focus();
                  }}
                />
              </div>
            )}
            {qaThread.map((m, i) => (
              <div key={i} className="reader-ai-turn">
                <div className="reader-ai-q">{m.q}</div>
                {m.pending ? (
                  <PendingBlock turn={m} scope={m.scope} progress={qaProgress} podcast={m.podcast} />
                ) : m.error ? (
                  <div className="reader-ai-a-error">
                    {m.errorCode === 'guest_quota_exhausted' ? (
                      <>
                        游客今日的 AI 试用已用完 ·
                        <button type="button" className="guest-inline-login" onClick={() => onGuestLogin?.()}>登录后继续使用</button>
                      </>
                    ) : m.error}
                    {m.canRefine && <NarrowQuestion turn={m} onPick={handleNarrow} disabled={qaLoading} />}
                  </div>
                ) : (
                  <AnswerBlock turn={m} onOpenRef={handleOpenRef} onNarrow={handleNarrow} disabled={qaLoading} />
                )}
              </div>
            ))}
          </div>

          <div className="reader-ai-composer">
            {qaFreshQuestion && <p className="tiny-meta" role="status">将单独回答这个问题</p>}
            <textarea
              className="reader-ai-input"
              ref={inputRef}
              rows={2}
              value={qaInput}
              placeholder={qaScope === 'article' ? (activePodcast ? '问问本期播客…' : '问问这篇文章…') : `问问${guest ? '默认订阅' : '你订阅'}的内容…`}
              onChange={(e) => setQaInput(e.target.value)}
              onCompositionStart={() => { composingRef.current = true; }}
              onCompositionEnd={() => {
                // 延一拍再解除:Safari 的确认回车在 compositionend 之后同步到达
                window.setTimeout(() => { composingRef.current = false; }, 0);
              }}
              onKeyDown={(e) => {
                // 输入法组字中的回车是「确认候选词」,不是发送(三重判据见 composingRef 注)
                const composing = composingRef.current
                  || e.nativeEvent.isComposing
                  || e.keyCode === 229;
                if (e.key === 'Enter' && !e.shiftKey && !composing) {
                  e.preventDefault();
                  handleAsk();
                }
              }}
            />
            <div className="reader-ai-toolbar">
              <div className="reader-ai-seg" role="group" aria-label="提问范围">
                <button
                  type="button"
                  className={`reader-ai-seg-btn ${qaScope === 'article' ? 'is-on' : ''}`}
                  disabled={!activeArticle}
                  title={activeArticle ? (activePodcast ? '只基于本期播客的可用资料作答' : '只基于当前打开的这篇文章作答') : '先从中间选择一篇文章'}
                  onClick={() => switchScope('article')}
                >
                  {activePodcast ? '本期播客' : '本文'}
                </button>
                <button
                  type="button"
                  className={`reader-ai-seg-btn ${qaScope === 'subscription' ? 'is-on' : ''}`}
                  title={`在${guest ? '默认订阅' : '你订阅'}的内容里检索相关资料后作答`}
                  onClick={() => switchScope('subscription')}
                >
                  {guest ? '默认订阅' : '我的订阅'}
                </button>
              </div>
              <button
                type="button"
                className="reader-ai-send"
                onClick={handleAsk}
                disabled={qaLoading || !qaInput.trim()}
                aria-label="发送"
              >
                {qaLoading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
              </button>
            </div>
          </div>
        </aside>
      )}
    </>
  );
}
