import { createContext, useCallback, useContext, useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkRehype from 'remark-rehype';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import 'katex/dist/katex.min.css';
import { mediaProxyUrl, readerMediaProxyUrl } from '../api';
import { latinLang } from '../utils/readerText';
import remarkPaperLayout from '../utils/remarkPaperLayout';
import remarkArticleImages from '../utils/remarkArticleImages';
import { useLayer } from './layer/useLayer';
import { useCompactLayout } from '../hooks/useCompactLayout';
import { distance, midpoint, pinchTransform, settleTransform } from '../utils/pinchZoom';

// react-markdown 默认不渲染原始 HTML（无 rehype-raw），无 XSS 风险
// remark-math + KaTeX:渲染正文里的 $...$ / $$...$$ LaTeX(学术型源如 Lil'Log
// 公式密集，提取侧忠实保留 TeX 源码,渲染在此收口)。商业文章里的金额区间
// 「$350M ... $1B」会被 remark-math 把两个货币符号误配成一段行内公式；在 AST
// 里只把“带 M/B/亿等货币量级开头、闭合 $ 后紧跟第二个数字金额”的误配还原
// 为文本，正常的 $E=mc^2$、$2 + 2 = 4$ 与块级公式继续交给 KaTeX；要求明确
// 量级也避免把 `$2 + 2 = 4$ 2026` 这种数字公式 + 年份误判为金额区间。
function remarkCurrencyRangeGuard() {
  const currencyStart = /^\$\s*\d[\d,.]*\s?(?:[KMBT]\b|million\b|billion\b|trillion\b|万|亿)/i;
  const secondAmount = /^\s*\d[\d,.]*(?:\s?(?:K|M|B|T|million|billion|trillion|万|亿))?\b/i;

  return (tree, file) => {
    const source = String(file.value || '');
    const visit = (node) => {
      if (!Array.isArray(node?.children)) return;
      node.children = node.children.map((child) => {
        if (child.type === 'inlineMath') {
          const start = child.position?.start?.offset;
          const end = child.position?.end?.offset;
          if (Number.isInteger(start) && Number.isInteger(end)) {
            const raw = source.slice(start, end);
            if (currencyStart.test(raw) && secondAmount.test(source.slice(end))) {
              return { type: 'text', value: raw };
            }
          }
        }
        visit(child);
        return child;
      });
    };
    visit(tree);
  };
}

const MARKDOWN_PLUGINS = [remarkGfm, remarkBreaks, remarkMath, remarkCurrencyRangeGuard, remarkPaperLayout];

const IMAGE_DETECT_PROCESSOR = unified()
  .use(remarkParse)
  .use(remarkGfm)
  .use(remarkBreaks)
  .use(remarkMath)
  .use(remarkCurrencyRangeGuard)
  .use(remarkPaperLayout)
  .use(remarkRehype);

function hastContainsImg(node) {
  if (!node) return false;
  if (node.type === 'element' && node.tagName === 'img') return true;
  return Array.isArray(node.children) && node.children.some(hastContainsImg);
}

// 供分块译文在渲染器已就绪后按真实 Markdown→HAST 解析结果判定哪一块首次实际产出 <img>(Codex 复检 P3-1:
// 准确排除围栏/四空格缩进代码块与未定义引用,同时识别快捷引用 ![cover] + [cover]: url)。
function hasRenderedImage(text) {
  if (typeof text !== 'string' || !text.includes('![')) return false;
  try {
    const hast = IMAGE_DETECT_PROCESSOR.runSync(IMAGE_DETECT_PROCESSOR.parse(text));
    return hastContainsImg(hast);
  } catch {
    return false;
  }
}

// 首张正文图即时加载以稳住首屏,后续长文附图走原生懒加载,避免多图文章一打开就占满小带宽出口(issue #358 Wave P1)。
function rehypeImageLoading({ eagerFirst = true } = {}) {
  return (tree) => {
    let seen = 0;
    const visit = (node) => {
      if (node?.type === 'element' && node.tagName === 'img') {
        node.properties ||= {};
        node.properties.loading = eagerFirst && seen === 0 ? 'eager' : 'lazy';
        seen += 1;
      }
      if (Array.isArray(node?.children)) node.children.forEach(visit);
    };
    visit(tree);
  };
}

// 灯箱开关注入：img 组件是模块级常量（避免 react-markdown 每次渲染重解析），
// 故用 Context 把「放大」回调下传给 MarkdownImage，而非重建 components 表。
const LightboxContext = createContext(null);

// 图片取图路径注入（同为 Context，理由同上）：默认走登录面的媒体库阅读衍生代理（runtime 协商支持 reader-v1 时附带 variant）;
// 公开分享页(SharedArticlePage)传入指向 /api/public/share/{token}/media 的 builder——
// 访客没有会话,打默认代理只会吃 401 再回退直连,防盗链源(qbitai/mmbiz)直连又 403,整页裂图。
const ImageSrcContext = createContext(readerMediaProxyUrl);

// 正文图（图床波 v3.11 推翻早前「外链直连、不代理」决策）：统一经后端媒体库代理取图
// （命中本地缓存回文件；未命中后端即时下载；后端失败 302 回源）。衍生代理加载异常时先回退原图代理，
// 再回退原链直连，仍失败才落裂图占位——多层降级保证可用性只增不减。
function MarkdownImage({ node, alt, loading, ...props }) {
  const resolveSrc = useContext(ImageSrcContext);
  const primarySrc = resolveSrc(props.src);
  const rawProxySrc = resolveSrc === readerMediaProxyUrl
    ? mediaProxyUrl(props.src)
    : (resolveSrc(props.src, { original: true }) || primarySrc);
  const [prevPrimary, setPrevPrimary] = useState(primarySrc);
  const [failed, setFailed] = useState(false);
  const labelId = useId();
  const [loaded, setLoaded] = useState(false);
  const [src, setSrc] = useState(primarySrc);
  if (primarySrc !== prevPrimary) {
    setPrevPrimary(primarySrc);
    setSrc(primarySrc);
    setFailed(false);
    setLoaded(false);
  }
  const openLightbox = useContext(LightboxContext);
  // 缓存命中的图片可能在 onLoad 绑定前就 complete,挂载时兜底检查
  const imgRef = useCallback((el) => {
    if (el && el.complete && el.naturalWidth > 0) setLoaded(true);
  }, []);
  const handleError = useCallback(() => {
    setSrc((current) => {
      if (current === primarySrc && rawProxySrc && rawProxySrc !== current && rawProxySrc !== props.src) {
        return rawProxySrc; // 衍生图异常 → 先回退本地原图代理（保住防盗链源）
      }
      if (current !== props.src && props.src) return props.src; // 代理失败 → 原链直连
      setFailed(true);
      return current;
    });
  }, [primarySrc, props.src, rawProxySrc]);
  if (failed) {
    // 裂图态不加点击放大：没有可展示的原图
    // 语言标记跟着名字走(Codex E1-P2-02):英文正文容器标了 lang="en",组件自己的中文文案要显式标回 zh-CN,
    // 有 alt 时名字就是 alt,按它自己的语种标
    return (
      <span className="markdown-img-fallback" role="img" aria-label={alt || '图片加载失败'} lang={alt ? (latinLang(alt) || 'zh-CN') : 'zh-CN'}>
        <span className="micro-label" lang="zh-CN">图片加载失败</span>
        {alt ? <span className="markdown-img-fallback-alt">{alt}</span> : null}
      </span>
    );
  }
  // 图片包在真正的 <button> 里：原生可聚焦 + 自带全局焦点环，比 role=button 的 div 更规范。
  // 阅读窗格只展示一篇文章，正文图即时加载（不用 lazy，避免滚动时「现拉现出」）。
  return (
    <button
      type="button"
      className="markdown-img-button"
      // e.currentTarget（button 本体）作触发元素传出，关闭灯箱后焦点归还到它；
      // 灯箱先以已载入的预览图零等待上屏，后台请求原图代理升级高清，失败保留预览图（Codex P2-7）
      onClick={(e) => openLightbox?.(src, alt || '', e.currentTarget, src === props.src ? props.src : rawProxySrc)}
      // 名字 =「放大图片」+ alt:两段各标各的语言再用 aria-labelledby 拼起来,不继承正文容器的 lang(E1-P2-02);
      // 没有 alt 时整钮就是中文
      aria-labelledby={alt ? `${labelId}-act ${labelId}-alt` : undefined}
      aria-label={alt ? undefined : '放大图片'}
      lang={alt ? undefined : 'zh-CN'}
    >
      {alt && (
        <>
          <span id={`${labelId}-act`} lang="zh-CN" hidden>放大图片：</span>
          <span id={`${labelId}-alt`} lang={latinLang(alt) || 'zh-CN'} hidden>{alt}</span>
        </>
      )}
      <img
        {...props}
        src={src}
        ref={imgRef}
        alt={alt || ''}
        loading={loading || 'lazy'}
        decoding="async"
        referrerPolicy="no-referrer"
        className={loaded ? 'is-loaded' : ''}
        onLoad={() => setLoaded(true)}
        onError={handleError}
      />
    </button>
  );
}

import { parseDoramiEventHref } from '../utils/rankings';

// 行内引用注入（AI 问答 v3.32）与事件锚点回溯（公共日报 issue #366）：
// `[n](#dorami-cite-n)` 渲染成可点引用 chip；`[标题](#dorami-event-id)` 渲染成站内事件跳转钮（无回调时退化纯文本）。
const CitationContext = createContext(null);
const EventLinkContext = createContext(null);
const CITE_HREF_RE = /^#dorami-cite-(\d{1,2})$/;

function MarkdownAnchor({ node, href, children, ...props }) {
  const citations = useContext(CitationContext);
  const onOpenEvent = useContext(EventLinkContext);
  const match = CITE_HREF_RE.exec(href || '');
  if (match) {
    const num = Number(match[1]);
    if (citations) {
      return (
        <button
          type="button"
          className="reader-ai-cite"
          title={citations.titleFor?.(num) || undefined}
          onClick={() => citations.onCite?.(num)}
        >
          {num}
        </button>
      );
    }
    return <span>[{num}]</span>;
  }
  const eventId = parseDoramiEventHref(href);
  if (eventId != null) {
    if (typeof onOpenEvent === 'function') {
      return (
        <button
          type="button"
          className="reader-event-ref"
          onClick={() => onOpenEvent({ event_id: eventId })}
        >
          {children}
        </button>
      );
    }
    return <span>{children}</span>;
  }
  return <a href={href} {...props} target="_blank" rel="noreferrer">{children}</a>;
}

const MARKDOWN_COMPONENTS = {
  img: MarkdownImage,
  a: MarkdownAnchor,
};

// 图片灯箱：全屏深色遮罩居中放大原图；点任意处或 Esc 关闭。挂到 document.body
// （portal）以避开阅读器内可能的 transform 祖先成为 fixed 包含块的坑。
// issue #230(审计 M-40):层的行为走层原语 useLayer(kind='modal',不锁 body 滚动——与此前一致):
// Esc 经层栈、下层 inert、焦点进出,手机壳里入返回键层栈(系统返回关灯箱、不关正文页);
// 手机壳另有一枚关闭钮(读屏与 iOS 主屏幕独立窗口的出口,拍板 33);触屏双指缩放 / 放大后单指平移,
// 几何在 utils/pinchZoom.js;轻点:未放大即关闭、已放大先复位。鼠标与桌面行为不变(点任意处关)。
function ImageLightbox({ src, fullSrc, alt, onClose }) {
  const rootRef = useRef(null);
  const imgRef = useRef(null);
  const compact = useCompactLayout();
  const [loadedFullSrc, setLoadedFullSrc] = useState('');
  useEffect(() => {
    if (!fullSrc || fullSrc === src || typeof Image === 'undefined') return undefined;
    let cancelled = false;
    const loader = new Image();
    loader.referrerPolicy = 'no-referrer';
    loader.onload = () => {
      if (!cancelled) setLoadedFullSrc(fullSrc);
    };
    loader.onerror = () => {};
    loader.src = fullSrc;
    return () => {
      cancelled = true;
    };
  }, [fullSrc, src]);
  const displaySrc = loadedFullSrc && loadedFullSrc === fullSrc ? loadedFullSrc : src;
  useLayer({
    open: true,
    onClose,
    kind: 'modal',
    panelRef: rootRef,
    scrollLock: false,
    initialFocus: (panel, { keyboard }) => (keyboard ? panel?.querySelector('.reader-lightbox-close') : null) || panel,
  });

  // 触屏手势(只认 pointerType === 'touch';鼠标走 onClick)
  const pointers = useRef(new Map());
  const gesture = useRef(null);
  const xf = useRef({ s: 1, tx: 0, ty: 0 });
  const lastPointer = useRef('mouse');
  const apply = (animate) => {
    const img = imgRef.current;
    if (!img) return;
    img.classList.toggle('is-gesturing', !animate);
    const { s, tx, ty } = xf.current;
    img.style.transform = s === 1 && tx === 0 && ty === 0 ? '' : `translate(${tx}px, ${ty}px) scale(${s})`;
  };
  const beginPinch = () => {
    const [a, b] = Array.from(pointers.current.values());
    const rect = imgRef.current?.getBoundingClientRect();
    if (!rect) return;
    const { s, tx, ty } = xf.current;
    gesture.current = {
      kind: 'pinch',
      start: { s0: s, t0: { x: tx, y: ty }, m0: midpoint(a, b), d0: distance(a, b) },
      // 变换原点在图片中心:变换后外框的中心 = 原中心 + 平移
      center: { x: rect.left + rect.width / 2 - tx, y: rect.top + rect.height / 2 - ty },
    };
  };
  const beginPan = (point, tap) => {
    gesture.current = { kind: tap ? 'tap' : 'pan', p0: point, t0: Date.now(), moved: false, from: { ...xf.current } };
  };
  const onCloseButton = (event) => Boolean(event.target.closest?.('.reader-lightbox-close'));
  const handlers = {
    onPointerDown: (event) => {
      lastPointer.current = event.pointerType;
      if (event.pointerType !== 'touch' || onCloseButton(event)) return;
      pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (pointers.current.size === 1) beginPan({ x: event.clientX, y: event.clientY }, true);
      else if (pointers.current.size === 2) beginPinch();
    },
    onPointerMove: (event) => {
      if (event.pointerType !== 'touch' || !pointers.current.has(event.pointerId)) return;
      pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
      const g = gesture.current;
      if (!g) return;
      if (g.kind === 'pinch' && pointers.current.size >= 2) {
        const [a, b] = Array.from(pointers.current.values());
        xf.current = pinchTransform(g.start, g.center, midpoint(a, b), distance(a, b));
        apply(false);
        return;
      }
      const dx = event.clientX - g.p0.x;
      const dy = event.clientY - g.p0.y;
      if (!g.moved && Math.hypot(dx, dy) > 8) g.moved = true;
      if (g.moved && xf.current.s > 1) {
        xf.current = { s: xf.current.s, tx: g.from.tx + dx, ty: g.from.ty + dy };
        apply(false);
      }
    },
    onPointerUp: (event) => {
      if (event.pointerType !== 'touch' || !pointers.current.has(event.pointerId)) return;
      pointers.current.delete(event.pointerId);
      const g = gesture.current;
      const left = pointers.current.size;
      if (left === 1) {
        // 双指放开一指:剩下那指接着平移
        beginPan(Array.from(pointers.current.values())[0], false);
        return;
      }
      if (left > 0) return;
      gesture.current = null;
      if (g?.kind === 'tap' && !g.moved && Date.now() - g.t0 < 400) {
        if (xf.current.s > 1) { xf.current = { s: 1, tx: 0, ty: 0 }; apply(true); }
        else onClose();
        return;
      }
      const img = imgRef.current;
      xf.current = settleTransform(xf.current, { width: img?.offsetWidth || 0, height: img?.offsetHeight || 0 });
      apply(true);
    },
    onPointerCancel: (event) => {
      pointers.current.delete(event.pointerId);
      if (pointers.current.size === 0) {
        gesture.current = null;
        const img = imgRef.current;
        xf.current = settleTransform(xf.current, { width: img?.offsetWidth || 0, height: img?.offsetHeight || 0 });
        apply(true);
      }
    },
  };

  return createPortal(
    <div
      ref={rootRef}
      className="reader-lightbox"
      role="dialog"
      aria-modal="true"
      aria-label={alt || '图片预览'}
      tabIndex={-1}
      data-layer-panel=""
      {...handlers}
      // 鼠标 / 键盘:点任意处关闭(点图片本身也关闭,cursor: zoom-out);触屏由上面的手势判定,不走 click
      onClick={() => { if (lastPointer.current !== 'touch') onClose(); }}
    >
      <img ref={imgRef} className="reader-lightbox-img" src={displaySrc} alt={alt || ''} referrerPolicy="no-referrer" draggable={false} />
      {compact && (
        <button
          type="button"
          className="reader-lightbox-close"
          aria-label="关闭图片预览"
          onClick={(event) => { event.stopPropagation(); onClose(); }}
        >
          <X aria-hidden="true" />
        </button>
      )}
    </div>,
    document.body,
  );
}

// 阅读器统一 Markdown 渲染：正文、译文、AI 问答回答共用同一套插件/组件（图片兜底、外链新窗、点击放大）。
// 本文件是重实现(react-markdown / remark / rehype / KaTeX 与其样式全在这里),只经 ./ReaderMarkdown 的
// 动态 import 进来(issue #230 M-14:登录页与读者首屏不再预载 vendor-markdown,正文首开才拉)——
// 业务代码一律 import ReaderMarkdown,不直接 import 本文件(test/chunkSplit.test.mjs 守)。
// resolveImageSrc（可选）：图片取图路径 builder（url → 请求地址），缺省为登录面媒体库代理；
// 传入方需保证引用稳定（useCallback），否则每次渲染都会打散图片组件的 state。
// citations（可选，AI 问答）：{ titleFor(n) → 标题, onCite(n) } —— 激活行内引用 chip 渲染；
// 同样要求引用稳定（useMemo/useCallback）。
export default function ReaderMarkdown({ children, resolveImageSrc, citations, onOpenEvent = null, sourceUrl, eagerFirstImage = true }) {
  const markdownPlugins = useMemo(
    () => [...MARKDOWN_PLUGINS, [remarkArticleImages, { sourceUrl }]],
    [sourceUrl],
  );
  const rehypePlugins = useMemo(
    () => [rehypeKatex, [rehypeImageLoading, { eagerFirst: eagerFirstImage }]],
    [eagerFirstImage],
  );
  const [lightbox, setLightbox] = useState(null); // { src, alt } | null
  const triggerRef = useRef(null); // 触发放大的 button，关闭后焦点归还

  const openLightbox = useCallback((src, alt, triggerEl, fullSrc) => {
    if (!src) return;
    triggerRef.current = triggerEl || null;
    setLightbox({ src, fullSrc: fullSrc || src, alt });
  }, []);

  const closeLightbox = useCallback(() => {
    setLightbox(null);
    const el = triggerRef.current;
    // 等 DOM 卸载灯箱后再归还焦点，避免争抢
    if (el) requestAnimationFrame(() => el.focus());
  }, []);

  return (
    <ImageSrcContext.Provider value={resolveImageSrc || readerMediaProxyUrl}>
      <CitationContext.Provider value={citations || null}>
        <EventLinkContext.Provider value={onOpenEvent || null}>
          <LightboxContext.Provider value={openLightbox}>
            <ReactMarkdown remarkPlugins={markdownPlugins} rehypePlugins={rehypePlugins} components={MARKDOWN_COMPONENTS}>
              {children || ''}
            </ReactMarkdown>
            {lightbox ? (
              <ImageLightbox src={lightbox.src} fullSrc={lightbox.fullSrc} alt={lightbox.alt} onClose={closeLightbox} />
            ) : null}
          </LightboxContext.Provider>
        </EventLinkContext.Provider>
      </CitationContext.Provider>
    </ImageSrcContext.Provider>
  );
}

ReaderMarkdown.hasRenderedImage = hasRenderedImage;
