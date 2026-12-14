# 个人早报海报头条字重统一与慢网字体分片防跳方案(issue #367)

> 状态:进行中(2026-12-14 立项并实现,分支 `feat/issue-367-brief-font-stability`,开发版 `3.72.0-alpha`;实现方:Antigravity Gemini 4 Carbon High,检视方:待本地交叉检视)
> 关联 Issue:[#367](https://github.com/zlzfun/DoramiSourceArchive/issues/367)

## 1. 背景与根因

外网部署节点在 `#358` 落地传输压缩与按需分包后,HTML / CSS / JS / 早报 JSON 在约 `1s` 内即可完成加载并渲染上屏;但在公网出口约 `1 Mbps`(`~125–140 KB/s`)带宽上限下,打开「个人早报」(`PersonalBriefPage`)后数秒内标题字体会反复变化、折行跳动:

1. **海报头条独占 `900` 字重带来的传输与跨日漏片**:`Dorami Serif` 按字频切 101 片 `unicode-range` × `600 / 900` 两档字重。全站仅 `.bp-title` 一处使用 `900` 字重,一期早报冷缓存下除 `600` 约 15–18 片(`~720 KB`)外还需额外下载 `900` 约 8–12 片(`~450 KB`),合计 `.woff2`(已为 Brotli 压缩,不可再被 `gzip` 压缩)达 `~1.2 MB`(`1 Mbps` 下排空约 `7–9s`);且即使已有 1 年缓存,`900` 每日仅由单条二三十字头条触发,次日换新头条仍常撞上 3–6 片未缓存分片(`1.5–2.5s`)。
2. **20+ 分片独立 `font-display: swap` 拼图式局部变字**:每个 `unicode-range` 的 `@font-face` 拥有独立替换生命周期且无超时上限,慢网数秒内每隔数百毫秒到达一片即单独替换该片覆盖的几个汉字,导致同一行标题局部汉字分批变体、字宽与行高连续微抖。(注:不可在 101 片 `@font-face` 上裸改 `font-display: optional`,否则跨日部分分片命中缓存、部分未命中超时会导致同一标题内永久混排思源宋体与回退字体。)
3. **`DisplayTitle` + `useTitleFit` 先锁回退折行、后重算真字宽折行的收尾大跳排**:桌面早报头条与板块条目标题挂载首帧(`useLayoutEffect`)按回退字体字宽测量并锁死 `.is-fit`(`white-space: nowrap` + `.ts-nl` 硬换行);待数秒后在途分片全部下完触发 `document.fonts` `loadingdone` / `fonts.ready`,全页约 20 个标题统一 `refit(true)` 重算断行,一旦词块跨行或行数增减即引发整张海报与双栏网格高度跳变。

## 2. 用户拍板结论(2026-12-14)

经单文件内嵌真字形的四视图对比样页(`1:1 上下对照` / `整幅原地切` / `双栏同屏` / `手机 390 并排`,亮暗 × 瓷墨宣)目检拍板:

1. **海报头条 `.bp-title` 字重由 `900` 改为 `600`**:全站正文字体与标题字重彻底收敛为 `400 / 600` 两档(登录与品牌演出豁免不变)。复用既有 `dorami-serif-v1` 的 `600` 分片、零新增仓库二进制体积,首屏冷载直接减掉 `~450 KB` 的 `900` 分片请求,且头条与板块条目共享同一 `600` 分片缓存池。
2. **慢网首次冷缓存呈现策略 = 短等待窗口(`300ms`)+ 超时本屏锁定回退字体栈(全程零跳动)+ 后台静默暖缓存**:
   - 早报取到 `edition` 数据后、撤销骨架屏(或切换版面)前,按当期实际渲染文本提取所需 `Dorami Serif 600` 与 `Dorami Latin Serif`(`600` / `italic 400`)字符集:
     - **内存已就绪**:同步 `0ms` 直出思源宋体;
     - **浏览器磁盘缓存或快网在 `300ms` 内到齐**:直接以完整思源宋体上屏并一次算出最终 `useTitleFit` 折行,零闪烁零跳排;
     - **超出 `300ms` 仍未下齐(慢网首次冷加载)**:本屏早报(含移动端长按预览卡 `BriefPeek`)挂 `.is-font-fallback` 锁定本地回退字体栈,阅读全程(滚动、收藏、展开「另见」、后台同版轮询、`visibilitychange`)绝不中途换字、不触发 `useTitleFit` 重排;同时后台继续静默完成 `FontFaceSet.load` 将本屏所需 `.woff2` 写入 1 年 HTTP 缓存,下次进入或切换版期即首帧直出完整思源宋体。

## 3. 部署顺序与混版本兼容(硬规则 12)

本波为纯前端静态资产与排版门控改动,不触及后端 API、数据库 schema、Archive Sync 九流字段或枚举取值:

1. **新外网 + 旧内网 / 旧外网 + 新内网**:两侧前端静态包各自独立随容器镜像或裸机 `dist/` 同源发出,Archive Sync 不传输前端静态文件,双向零契约耦合。
2. **已打开旧标签页、在线回滚与历史设计样页防 404**:
   - `frontend/index.html` 切换引用新增的仅 `600` 字重声明表 `/fonts/dorami-serif-v1/dorami-serif-600.css`(明文由 `201.8 KB` 减半至 `101.2 KB`,预压 `.gz` 约 `30.4 KB`,且省去浏览器注册 101 条无用 `900` 规则);
   - 既有 `dorami-serif-v2.css`、`dorami-serif.css`、`dorami-latin.css` 与目录内全部 `.woff2` 文件(含 `900` 分片)原位保留不动,`scripts/build_dorami_serif.py` 重跑时同步写出三份 CSS,保证旧缓存 HTML、在线回滚及 `docs/design/` 样页引用均零 404。

## 4. 实现清单

1. **字体声明表与生成脚本**:
   - `scripts/build_dorami_serif.py` 新增写出 `dorami-serif-600.css`(仅含 `600` 字重 101 片声明),保留 `dorami-serif-v2.css` 与 `dorami-serif.css` 兼容写出;
   - 生成 `frontend/public/fonts/dorami-serif-v1/dorami-serif-600.css`,更新 `frontend/index.html` 引用。
2. **样式与字重护栏**:
   - `frontend/src/index.css`:`.bp-title` 的 `font-weight` 由 `900` 改为 `600`;新增 `:is(.bp-sheet, .bp-peek).is-font-fallback` 将 `--font-serif`、`--font-score`、`--font-serif-latin` 指向不含自托管 WebFont 的本地回退栈(兼容 `[lang="en"]` 变量转接);
   - `frontend/test/typography.test.mjs`:移除 `.bp-title` 的 `900` 例外(全站严格只用 `400 / 600`),新增 `dorami-serif-600.css` 与旧表并存守卫。
3. **早报整页字体门控与 `useTitleFit` 协同**:
   - 新增纯函数模块 `frontend/src/utils/briefFontGate.js`:提取当期早报衬线字符请求(`collectBriefFontRequests`,区分桌面/移动与 `preferChinese` 避免多拉未用到的西文正体/斜体分片)、校验证书族已注册并就绪(`areBriefFontsReady`,防范 W3C `FontFaceSet.check` 对未注册字体族恒返 `true` 的规范陷阱)、带超时预算等待与后台静默暖缓存(`settleBriefFonts` / `warmBriefFonts`);
   - `frontend/src/components/PersonalBriefPage.jsx`:在 `loadToday`(仅当前展示今日版且未锁定同版时等待预算,请求序号 `order.current` / `order.adopt` 闭合防并发乱序)与往期详情拉取中接入 `settleBriefFonts`;渲染期采用 React 19 StrictMode 幂等纯读取 + `useLayoutEffect` 提交锁定当前 `editionFontKey`,确保同版阅读期间滚动/交互零翻转、跨版或重入时自动升级已暖好的思源宋体;移动端长按 `BriefPeek` 同步透传 `fontFallback`;
   - `frontend/src/hooks/useTitleFit.js`:`onFonts` 回调遇到 `.is-font-fallback` 容器直接跳过 `refit(true)` 克隆测量;
   - 新增单测 `frontend/test/briefFontGate.test.mjs`。
4. **文档同波**:更新 `docs/frontend/conventions.md`、`docs/README.md`、`docs/decisions.md`、`docs/backlog.md`、`docs/version-history.md`,跑通 `scripts/check_docs.py`。

## 5. 检视与验证记录

- 待实现完成后执行本地交叉检视与隔离栈端到端目检。
