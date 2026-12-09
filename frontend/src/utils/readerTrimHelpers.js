// Wave P1 阅读器分包与请求收敛纯函数(issue #358;拆入纯 .js 供组件与单测同源调用)。

const registeredResetters = new Set();

export function resetAllDualLazyLoaders() {
  registeredResetters.forEach((reset) => reset());
}

// 双形态按需组件加载器(桌面 / 移动阅读壳、桌面 / 移动设置面板共用):
// - 首次加载失败时把错误保存在 failed[key],渲染期只经 readError 纯读取(绝不在渲染期清除!
//   React 19 并发渲染在提交到 ErrorBoundary 前会同步重放一次渲染,若首次渲染即清空则会误发第二次请求:Codex 复检 P1-1 / P1-2);
// - 错误仅在 ErrorBoundary 已经提交后(componentDidCatch)或用户显式点击「重试」/ 重新打开入口时由 clearFailure / clearAllFailures 清除;
// - 跨断点后台加载对侧形态失败时调 clearFailure 清掉错误、保留已挂载形态继续运行,不拆毁当前视图与播放器。
export function createDualLazyLoader(importers) {
  const cache = { desktop: null, mobile: null };
  const pending = { desktop: null, mobile: null };
  const failed = { desktop: null, mobile: null };
  const clearAllFailures = () => {
    failed.desktop = null;
    failed.mobile = null;
  };
  registeredResetters.add(clearAllFailures);
  return {
    cache,
    failed,
    load(isMobile) {
      const key = isMobile ? 'mobile' : 'desktop';
      if (cache[key]) return Promise.resolve(cache[key]);
      if (!pending[key]) {
        pending[key] = importers[key]().then(
          (mod) => {
            failed[key] = null;
            cache[key] = mod.default;
            return mod.default;
          },
          (error) => {
            pending[key] = null;
            failed[key] = error;
            throw error;
          },
        );
      }
      return pending[key];
    },
    readError(key) {
      return failed[key];
    },
    clearFailure(key) {
      failed[key] = null;
    },
    clearAllFailures,
    dispose() {
      registeredResetters.delete(clearAllFailures);
    },
  };
}

// 判断已拉到的往期列表是否已反映今日当前终态版次(Codex P2-2):
// 后端允许同一天保留多条 failed 修订(历史接口只排除 superseded),故按当天最大 revision 的行比对版次与状态;
// 若今日为 ready/degraded,同时确认同日不再残留尚未被替换的旧 ready/degraded 行。
export function historyMatchesToday(items, data) {
  if (!items) return false;
  const ed = data?.edition;
  if (!ed?.report_date) return true;
  const status = ed.status || data?.status;
  const sameDay = items.filter((row) => row.report_date === ed.report_date);
  if (sameDay.length === 0) return false;
  const latest = sameDay.reduce(
    (best, row) => ((row.revision ?? 0) > (best.revision ?? 0) ? row : best),
    sameDay[0],
  );
  if (latest.revision !== ed.revision || latest.status !== status) return false;
  if (status === 'ready' || status === 'degraded') {
    const hasStalePublished = sameDay.some(
      (row) => row.revision !== ed.revision && (row.status === 'ready' || row.status === 'degraded'),
    );
    if (hasStalePublished) return false;
  }
  return true;
}
