# 个人早报海报头条字重统一与慢网字体分片防跳方案(issue #367)

> 状态:进行中(2026-12-14 立项并实现,分支 `feat/issue-367-brief-font-stability`,开发版 `3.72.0-alpha`;实现方:Antigravity Claude Opus 4.6,检视方:Codex CLI `gpt-6.2-astra`)
> 关联 Issue:[#367](https://github.com/zlzfun/DoramiSourceArchive/issues/367)

## 1. 背景与根因

外网部署节点在 `#358` 落地传输压缩与按需分包后,HTML / CSS / JS / 早报 JSON 在约 `1s` 内即可完成加载并渲染上屏;但在公网出口约 `1 Mbps`(`~125–140 KB/s`)带宽上限下,打开「个人早报」(`PersonalBriefPage`)后数秒内标题字体会反复变化、折行跳动:

1. **海报头条独占 `900` 字重带来的传输与跨日漏片**:`Dorami Serif` 按字频切 101 片 `unicode-range` × `600 / 900` 两档字重。全站仅 `.bp-title` 一处使用 `900` 字重,一期早报冷缓存下除 `600` 约 15–18 片(`~720 KB`)外还需额外下载 `900` 约 8–12 片(`~450 KB`),合计 `.woff2`(已为 Brotli 压缩,不可再被 `gzip` 压缩)达 `~1.2 MB`(`1 Mbps` 下排空约 `7–9s`);且即使已有 1 年缓存,`900` 每日仅由单条二三十字头条触发,次日换新头条仍常撞上 3–6 片未缓存分片(`1.5–2.5s`)。
2. **20+ 分片独立 `font-display: swap` 拼图式局部变字**:每个 `unicode-range` 的 `@font-face` 拥有独立替换生命周期且无超时上限,慢网数秒内每隔数百毫秒到达一片即单独替换该片覆盖的几个汉字,导致同一行标题局部汉字分批变体、字宽与行高连续微抖。(注:不可在分片 `@font-face` 上裸改 `font-display: optional`,否则跨日部分分片命中缓存、部分未命中超时会导致同一标题内永久混排思源宋体与回退字体。)
3. **`DisplayTitle` + `useTitleFit` 先锁回退折行、后重算真字宽折行的收尾大跳排**:桌面早报头条与板块条目标题挂载首帧(`useLayoutEffect`)按回退字体字宽测量并锁死 `.is-fit`(`white-space: nowrap` + `.ts-nl` 硬换行);待数秒后在途分片全部下完触发 `document.fonts` `loadingdone` / `fonts.ready`,全页约 20 个标题统一 `refit(true)` 重算断行,一旦词块跨行或行数增减即引发整张海报与双栏网格高度跳变。

## 2. 用户拍板结论(2026-12-14)

经单文件内嵌真字形的四视图对比样页(`1:1 上下对照` / `整幅原地切` / `双栏同屏` / `手机 390 并排`,亮暗 × 瓷墨宣)目检拍板:

1. **海报头条 `.bp-title` 字重由 `900` 改为 `600`**:全站正文字体与标题字重彻底收敛为 `400 / 600` 两档(登录与品牌演出豁免不变)。复用既有 `dorami-serif-v1` 的 `600` 分片、零新增仓库二进制体积,首屏冷载直接减掉 `~450 KB` 的 `900` 分片请求,且头条与板块条目共享同一 `600` 分片缓存池。
2. **慢网首次冷缓存呈现策略 = 短等待窗口(`300ms`)+ 超时本屏锁定回退字体栈(全程零跳动)+ 后台静默暖缓存**:
   - 按当期实际渲染文本提取所需 `Dorami Serif 600` 与 `Dorami Latin Serif`(`600` / `italic 400`)字符集:
     - **内存已就绪**:同步 `0ms` 直出思源宋体;
     - **所有首次上屏的新键(首屏、往期切换、命中 `cacheRef` 往期、点「回到今天」、切换「优先显示中文」)在 `300ms` 内到齐**:直接以完整思源宋体上屏并一次算出最终 `useTitleFit` 折行,零闪烁零跳排(同版切换语言偏好等待磁盘缓存期间保持上一帧版面不闪骨架屏);
     - **超出 `300ms` 仍未下齐(慢网首次冷加载)**:本屏早报(含移动端长按预览卡 `BriefPeek`)挂 `.is-font-fallback` 锁定本地回退字体栈,阅读全程(滚动、收藏、展开「另见」、后台同版轮询、来源可见性删项、`visibilitychange`)绝不中途换字、不触发 `useTitleFit` 重排;同时后台继续静默完成 `FontFaceSet.load` 将本屏所需 `.woff2` 写入 1 年 HTTP 缓存,下次进入或切换版期即首帧直出完整思源宋体;
     - **同版已锁思源宋体期间后台补入 `title_zh`**:仅对新译题或斜体原题分片尚未就绪的条目暂扣为原已就绪标题(`projectReadyBriefEdition`),待后台 `warmBriefFonts` 拉齐分片后再整条换上,杜绝补译绕过门禁重现晚到换字。

## 3. 部署顺序与混版本兼容(硬规则 12)

本波为纯前端静态资产与排版门控改动,不触及后端 API、数据库 schema、Archive Sync 九流字段或枚举取值:

1. **新外网 + 旧内网 / 旧外网 + 新内网**:两侧前端静态包各自独立随容器镜像或裸机 `dist/` 同源发出,Archive Sync 不传输前端静态文件,双向零契约耦合。
2. **已打开旧标签页、历史设计样页与双方向回滚行为**:
   - **新镜像服务旧缓存 HTML / `docs/design/` 样页**:`frontend/index.html` 切换引用新增的 `600` 互不重叠声明表 `/fonts/dorami-serif-v1/dorami-serif-600.css`(明文由 `201.8 KB` 降至 `87.3 KB`,构建预压 `.gz` 为 `29,128 B` ≈ `29.1 KB`,且消除跨片重叠与 101 条无用 `900` 规则);同目录既有 `dorami-serif-v2.css`、`dorami-serif.css`、`dorami-latin.css` 与全部 `.woff2` 文件(含 `900` 分片)原位保留,`scripts/build_dorami_serif.py` 在清空目录前强制校验 `600 / 900` 齐全并同步写出三份 CSS,旧 HTML 访问新静态目录零 404;
   - **新 HTML 刚加载后立刻把容器镜像回滚到 `#367` 之前的 `origin/main`**:旧镜像不含 `dorami-serif-600.css`,此时尚未刷新的新标签页在拉取该 CSS 时会返回 404,`Dorami Serif` 不会注册进 `document.fonts`;`areBriefFontsReady` 先校验字体族已注册(拦截 W3C 未注册字体族 `check() === true` 陷阱),立即无需空等 `300ms` 将早报锁定至 `.is-font-fallback` 本地回退字体栈正常阅读(已注册的 `Dorami Latin Serif` 仍继续后台预热),用户刷新页面(`index.html` 为 `no-cache`)即切回旧镜像自带的 `dorami-serif-v2.css`。

## 4. 实现清单

1. **互不重叠的 `600` 字体声明表与生成脚本守卫**:
   - `scripts/build_dorami_serif.py`:在清空 `OUT_DIR` 前强制校验 `--weights` 同时包含 `600` 与 `900`(防误传单字重删掉线上入口或兼容资产);按 CSS 逆序声明优先级与各分片有效 `cmap`(`declared ∩ slice_cmap`)消重写出 99 条两两互不重叠的 `dorami-serif-600.css`(消除原表 371 个跨片重叠码位,如 `'8.2 '` 不再误拉 `117 KiB` 的 `096` 分片,被完全遮蔽的 `075 / 076` 不再冗余声明),同时保留 `--css-600-only` 与旧表 `dorami-serif-v2.css` / `dorami-serif.css` 兼容写出;
   - 更新 `frontend/public/fonts/dorami-serif-v1/dorami-serif-600.css` 与 `frontend/index.html`。
2. **样式与字重护栏**:
   - `frontend/src/index.css`:`.bp-title` 的 `font-weight` 由 `900` 改为 `600`;新增 `:is(.bp-sheet, .bp-peek).is-font-fallback` 将 `--font-serif`、`--font-score`、`--font-serif-latin` 指向不含自托管 WebFont 的本地回退栈(兼容 `[lang="en"]` 变量转接);
   - `frontend/test/typography.test.mjs`:全站字重护栏严格只认 `400 / 600`,新增 `headlineWeightViolations` 显式锁死 `.bp-title` 为 `600`(配 `900`、`400` 与漏写字重三项反向对照),并逐条校验 `dorami-serif-600.css` 99 条规则零码位重叠与分片存在性。
3. **早报整页统一字体门控与 `useTitleFit` 协同**:
   - `frontend/src/utils/briefFontGate.js`:
     - 由仓内 `dorami-latin-{600,400i}-{latin,latin-ext}.woff2` 真实 `cmap ∩ unicode-range` 生成 85 段(506 码位)精确覆盖表 `LATIN_SERIF_RANGES`,将越南语 `ệ`(`U+1EC7`)等西文扩展缺字与汉字/全角标点精确溢出回补至 `Dorami Serif`,并保留 `U+0020` / `U+00A0` / 全角空格 `U+3000` 等排版空白字符;
     - 抽出页面与门禁共用的单一分组/分数降序补排/头条选择函数 `groupBriefEdition`,以及精确单句文案函数 `resolveBriefStaticTitle` / `emptyEditionTitleOf` / `degradedHeadlineTitleOf`;
     - `editionFontKeyOf` 仅绑定版期、语言偏好与版式(不含条目数),配 `projectReadyBriefEdition` 在同版锁思源宋体时暂扣分片未就绪的新补 `title_zh`;
     - `warmBriefFonts` / `settleBriefFonts` 支持部分字体族缺失时继续预热其余已注册字体族,并支持 `AbortSignal` 立即清理预算定时器;
   - `frontend/src/components/PersonalBriefPage.jsx`:移除旧 `staged` 暂存表;后台请求(看往期时的今日预取、`heldToday` 暂存、同版轮询)只调用 `warmBriefFonts` 不写回退状态,前台请求仅在 `order.adopt` / `!cancelled` 通过后才提交单次超时标记并在上屏前复核 `areBriefFontsReady`;所有未在内存就绪的新锁键统一走 `fontSettling` effect 的 `300ms` 预算门禁,向 `Headline` / `MobileHeadline` / `BriefItem` / `BriefPeek` 显式透传 `shownPreferChinese`,并以 `TitleFontModeContext.Provider` 包裹版面;
   - `frontend/src/hooks/useTitleFit.js`:导出 `TitleFontModeContext`,恢复 `useLayoutEffect(() => { refit(); }, [refit, fontMode])` 显式依赖数组(消除无关重渲染切 `.is-probe` 的同步布局抖动,同时保证离开回退态绘制前按真字宽重算),并在 `fallback` 模式下跳过 `loadingdone` 重测;
   - 新增单测 `frontend/test/briefFontGate.test.mjs`。
4. **文档同波**:更新 `docs/frontend/conventions.md`、`docs/README.md`、`docs/decisions.md`、`docs/backlog.md`、`docs/version-history.md`,跑通 `scripts/check_docs.py`。

## 5. 检视与验证记录

- **实现方**:Antigravity(`Claude Opus 4.6`)
- **检视方**:Codex CLI(`gpt-6.2-astra`,会话 `01a27388-f5d0-7822-86b1-5a77fe5c3f1b`)
- **R1 检视结论与逐条处置(共 12 条:0 P0 / 1 P1 / 6 P2 / 5 P3,全部接受并成批修复)**:
  1. `F1`[P1,接受已修]:同版补入 `title_zh` 绕过门禁 / 同版删项解除回退锁 → `editionFontKeyOf` 移除 `items.length`,新增 `projectReadyBriefEdition` 在同版锁思源宋体时暂扣分片未就绪的新译题直至后台 `warmBriefFonts` 完成;
  2. `F2`[P2,接受已修]:后台预热与取消请求残留 `fallback` → 退役 `staged` 暂存表,后台请求只调 `warmBriefFonts`,前台超时标记仅在 `order.adopt` / `!cancelled` 后单次提交且渲染前复核 `areBriefFontsReady`;
  3. `F3`[P2,接受已修]:切换中文偏好与命中 `cacheRef` 往期跳过 `300ms` 预算 → 所有未就绪新锁键统一走 `fontSettling` effect 的 `300ms` `settleBriefFonts` 门禁,同版切语言期间保持上一帧 `shownPreferChinese` 不闪骨架屏;
  4. `F4`[P2,接受已修]:西文跨族回落(`Việt Nam` `ệ`)与全角空格(`U+3000`)漏片 → 改用真实 WOFF2 `cmap ∩ unicode-range` 85 段覆盖表,仅过滤 ASCII 控制字符;
  5. `F5`[P2,接受已修]:首次加载错误态漏检错误句、空版多拉未显示文案 → 抽出 `resolveBriefStaticTitle` / `emptyEditionTitleOf` / `degradedHeadlineTitleOf` 由 JSX 与门禁共用精确单句;
  6. `F6`[P2,接受已修]:重叠 `unicode-range` 让 `8.2` 额外拉取 `117 KiB` 的 `096` 分片 → `build_dorami_serif.py` 按逆序声明优先级与有效 `cmap` 生成 99 条互不重叠的 `dorami-serif-600.css`;
  7. `F7`[P2,接受已修]:`useTitleFit` 无依赖 `useLayoutEffect` 在无关更新上同步测量全部标题 → 经 `TitleFontModeContext` 传入 `fontMode`,恢复 `[refit, fontMode]` 依赖数组;
  8. `F8`[P3,接受已修]:历史未排序重大事件的移动头条预热错条目 → 页面与门禁共用 `groupBriefEdition`;
  9. `F9`[P3,接受已修]:单字体族缺失取消其余可用字体族预热 → `warmBriefFonts` 对所有已注册字体族照常发起 `load`,缺族时 `settleBriefFonts` 不空挂 `300ms`;
  10. `F10`[P3,接受已修]:`build_dorami_serif.py --weights 900` 清空目录后漏写 `600` 入口 CSS → 清空 `OUT_DIR` 前强制校验 `600` 与 `900` 齐全;
  11. `F11`[P3,接受已修]:字重测试允许 `.bp-title` 退成 `400` → 新增 `headlineWeightViolations` 显式断言 `.bp-title` 为 `600` 并补 `400` 与缺省反例;
  12. `F12`[P3,接受已修]:移动规范字重、时序描述、`index.html` gzip 体积注释与回滚双向边界同步更新。
- **R2 复检结论与逐条收口**:
  - R2 对照清单复检 `9c98b2f6..1f47a3e7`:`F4`、`F6`、`F7`、`F8`、`F9`、`F10`、`F11`、`F12` 8 项通过,未发现 P0/P1,复现 4 项 P2 边界(`F1` 切偏好等待期间同版补译短路与手机删头条后新头条首次露出斜体原题、`F2` 等待期间切偏好残留旧键 `preSettledKey`、`F3` 回退态删项后切偏好短暂显示旧条目及切入往期骨架未清空旧锁、`F5` 恢复今日旧版次时在途 `detailLoading` 遮盖今日错误态);
  - 已针对性修齐:`resolveBriefPosterState` 统一骨架与静态文案优先级;已超时的预算以 `{ key, epoch }`(`timedOutFont`,绑定单调递增的选择代次 `choiceEpoch`)随已采纳的 `today`(在 `putToday` 落地那一拍核验键与代次后写入)与 `detail` 状态保存,目标实际上屏时先复核 `areBriefFontsReady` 再单次消费,偏好/版式切换或用户主动切日期/版次即递增 `choiceEpoch` 作废(既消除自动换版淡出与恢复往期等今日完成时的二次 `300ms` 等待,也拦截淡出窗口内切走偏好再切回的 ABA 误复用,已配 React 19 `StrictMode` 分段时序与偏好往返测试);进入骨架屏立即清空 `gate.key`;`holdPreviousEdition` 恒以最新 `rawEdition` 条目集为底并在回退态同步更新 `gate.edition`;`fontSettling` 结算严格核验 `latest.reqs` 并对在途补译保留初始已就绪基线;`projectReadyBriefEdition` 纳入移动端新头条首次露出斜体原题判定(`hideOrig`)。
