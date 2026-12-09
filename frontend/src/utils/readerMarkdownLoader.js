// ReaderMarkdownView(react-markdown + remark / rehype + KaTeX)的按需加载器(issue #230 审计 M-14;
// issue #358 Wave P1 改为阅读意图驱动预热,移除挂载 +5s 无条件拉取)。
// 单例:同一会话只拉一次;失败不缓存,下次调用重试。组件侧入口见 components/ReaderMarkdown.jsx。
let view = null;
let pending = null;

export function loadedReaderMarkdownView() {
  return view;
}

export function loadReaderMarkdownView() {
  if (view) return Promise.resolve(view);
  if (!pending) {
    pending = import('../components/ReaderMarkdownView.jsx').then(
      (mod) => {
        view = mod.default;
        return view;
      },
      (error) => {
        pending = null;
        throw error;
      },
    );
  }
  return pending;
}

// 桌面悬停(150ms 去抖后)等推测性预热:省流量模式与 2G 不预取(显式点开正文时走 loadReaderMarkdownView 按需拉)。
export function prefetchReaderMarkdownSpeculative() {
  if (typeof window === 'undefined' || view || pending) return;
  const connection = typeof navigator !== 'undefined' ? navigator.connection : null;
  if (connection && (connection.saveData || /(^|-)2g$/.test(connection.effectiveType || ''))) return;
  loadReaderMarkdownView().catch(() => {});
}
