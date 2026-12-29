# 运维排查手法(runbook)

> 状态:耐久参考(2026-10-21 自 Claude Code 自动记忆沉淀,文档整理波 issue #210)。只记**手法**,不含任何主机地址、账号或凭据;生产节点的连接方式与升级实录在运维者的私有笔记 / 个人技能里,不入库。

## 日报篇数不足 / 漏报

1. 先看候选池不是管线:`fetch_runs` 里 `fetched_count=0` 且 `status=success` 的源——站点改版会让采集器「成功抓到 0 条」静默停产(2026-09:IT之家 ID 进位、新智元改 WP REST 壳、OpenAI 上下文级 CF 挑战)。按 `fetched_date` 逐日看正文长度中位数可发现「正文退化成摘要」。
2. 逐环节:文章行(`fetched_date` vs `daily_brief_cursor`)→ KV `daily_brief_source_ids` 名单 → `last_run` 的 scanned / used / below_threshold / score_histogram → 日报 `extensions.items` / `extra_sources` → 容器日志里各阶段计数。
3. 重跑当日日报前先等分析 worker 评完新文章(约 40 篇 / 5 分钟),否则日报就地补评白费调用。
4. 评分可在容器内复现:脚本放挂载的 `data/` 目录,`resolve_llm_config().for_aux()` 即生产同款模型。

## cron 缺席 / 后端间歇停顿

- `docker compose logs backend | grep "was missed"` 看被 APScheduler 跳过的任务;库里 `fetch_runs` 按日计数(scheduled vs manual)是容器重建后唯一证据。
- 每 2 s curl `/api/runtime` 70 s,画出分钟级阻塞窗口;`/proc/<pid>/io` 两次采样看读写速率;`strace -f -y -e trace=openat,pread64 -p <pid>` 3–4 s 定位在读哪个文件。
- 已知病因与修法:播客全文处理每分钟全表重放(#68,改复合游标 + 失败记忆 + 轮级守门)、同步 DB / 下载校验跑在事件循环(#194,改 `asyncio.to_thread` + 元数据查询不 SELECT 正文)、cron 默认 1 s 宽限(统一 `misfire_grace_time=300`)、多期导读各占一个线程等回执锁(#334,改为协程层排队)。
- **健康检查正常、后台任务却成片不跑**:按任务名统计日志里的 `maximum number of running instances reached`(协程任务卡在自己的 `to_thread` 上)和 `was missed`(同步任务排不进线程池),按 5 分钟分桶看起止。几个互不相干的任务同一分钟开始被跳过、同一分钟恢复,而本机 `/api/health` 的访问日志没有断档,优先查默认线程池是不是被占满(2 核只有 6 个线程),再看那一分钟是什么成批开始的。这种情形下 `was missed` 落在同步任务上(`taxonomy_retag`、`personal_digest_schedule`、`personal_digest_pending`:它们要先排进线程池才开始计时);协程任务也成片 `was missed`、或健康检查有断档,多半是事件循环本身被拖住过,按上一条查。

## 内存占用高 / 长期读盘(issue #318 沉淀)

不附加调试器、不装工具也能定位到「哪个线程在读哪张表」:

- **内存形状**:`/proc/<pid>/status` 看 `RssAnon + VmSwap`(只看 RSS 会漏掉换出的部分);`/proc/<pid>/smaps` 按映射聚合——大量按 64MB 对齐的匿名段是 glibc 非主线程堆。连续采 10 分钟,总量平台化说明是高水位留存,不是持续泄漏;交换区骤降对的若是容器重建时间,说明不重启不归还。
- **谁在读**:每 0.2 秒读一次 `/proc/<pid>/task/*/syscall`(`pread64` 的第 4 个参数是文件偏移),窗口前后读每线程 `stat`(majflt)与 `io`,得到每线程的缺页、读量与页号。
- **读的是哪张表**:容器内只读连接查 `dbstat`(需 `ENABLE_DBSTAT_VTAB`,全库扫一遍)把页号映射回 b-tree,顺带得到各表体积与溢出页数。
- **一条 SQL 实际读了多少**:只读连接上跑一次,用 `/proc/self/io` 的 `rchar` 前后差量。列排在大文本列之后时,只取小列也会走完整条溢出页链。
- **本机复现分配器留存**:合成同等体量的数据,在 glibc 容器里用几个常驻线程轮流调用被测函数,每次读 `mallinfo2()` 的在用 / 空闲与 RSS。「在用不变、空闲逐线程累加、`malloc_trim(0)` 后 RSS 回落」即已释放未归还。
- 已知病因与修法:只为聚合取数却整行 `.all()` 再在 Python 里过滤(改只取聚合列 + SQL 侧粗筛)、高频查询取了排在大文本之后的列(改不取 / 按不可变行缓存)、租约内的重活排在第一次续租之前(改认领后立刻建 attempt、重活纳入续租保护)。
- 播客处理单反复重试:`podcast_stage_attempts` 按 `processing_id, error_code` 计数;`lease_expired_local_attempt` 单次出现属正常(重启就会有),同一处理单连续出现说明某一步跑不进租约——日志搜 `失去租约` / `连续 N 次租约到期`,里面有耗时;到上限后处理单是 `failed` / `lease_expired_retry_exhausted`,排除原因后由管理员重试。

## 播客单集进不了全文处理(issue #323 沉淀)

- 先看 landing 的记忆:KV `podcast_landing:attempts` 是「单集 → 最近一次结论」的 JSON,按 `kind / code` 计数就知道卡在哪一类。`gated` 是闸门(产物库容量、ASR 未就绪),10 分钟回访;`transient` 退避重试;`deterministic` / `exhausted` 24 小时复查。
- 「过大」先核对是不是真的大:订阅源声明的大小不可靠,判定以真实文件和 `max_audio_mb` 为准。「过长」对的是单集转写时长上限(生产配置),不是订阅源里写的时长。量到的值在 KV `podcast_source_media:rejections`(`seconds` / `bytes`、音频地址的 hash、取证时间):同一地址、30 天内、现在的上限仍容不下时,每天的复查不再下载。想立刻重新量,用管理端的显式校验接口(它不看这份记忆)。
- `artifact_store_capacity` 成片出现说明同时有几路下载占着配额;看 `podcast_artifacts` 的已发布音频占了多少、`total_quota_mb` 还剩多少。
## 精品导读语音报「回执缓存不足」(issue #326 沉淀)

- v3.70.3 起回执缓存满了会自己腾地方:压缩之后仍放不下,按从旧到新逐出已有成品的节目的回执音频。所以 `tts_receipt_cache_full` 只在「占着缓存的都逐不动」时出现——没有成品的音频(失败节目已合成的分段)、在途的调用,或者上限比单次预留还小。
- 先看管理面「TTS 回执缓存」:缺口已经减去可逐出的量,不为 0 才需要处理。再按节目归类回执目录里的音频:`bailian_tts_calls` 的行 id 就是文件名,`episode_id` 对到 `podcast_artifacts` 里有没有 `published` 的 `digest_audio_zh`。
- **不要手工删回执目录里的文件。** 每日备份要求每条 `succeeded` 有音频或 `<id>.evicted` 标记,手工删除不留标记,备份会以 `backup_paid_audio_missing_or_corrupt` 失败;没有成品的音频删掉后,同一份口播稿也无法重放。真要腾地方,调高 `tts_cache_max_bytes`。
- 容量等待最多 8 次(5 分钟、30 分钟、2 小时、之后每 6 小时),用完是终态 `failed`(`error_code` 仍在),不会自动重新排队,要手动「运行」。
- `tts_cached_audio_evicted`:某段已成功、音频被逐出、供应商的临时地址也取不回,而且这期节目找不到同一份口播文本的完好成品(找得到时导读流程自己用成品补上,不报错)。通常是成品文件损坏或记录被删;不会重新付费合成,先从备份恢复成品文件。
- 本地没有音频、也没有 `.evicted` 标记而报下载失败(`result_download_failed`)或 `tts_cached_audio_missing`:音频不是系统逐出的(手工删除、恢复不完整),按数据缺失处理。
- 回滚到 v3.70.2 及更早版本:只要发生过逐出,旧版本的每日备份会失败、旧恢复工具也不认含 `.evicted` 的归档。升级前的最后一份备份要留着作旧版本的恢复点;回滚期间用新版本的 `scripts/storage_backup.py` 做备份。

## 精品导读语音报「月度预算已满」(issue #322 沉淀)

- 先分清是真花完了还是被占着:`bailian_tts_calls` 按 `budget_period, status` 汇总 `count(*)`、`sum(cost_minor)`。`succeeded` 是真实花费;`authorized` 是结果未知、可能已计费的调用(跨月仍占预算,要对账,并拦住同一期节目的后续合成);`generated` 是已计费、音频还没落盘的分段(跨月仍占预算,再跑一次会从回执续做);`reserved` 是还没发出去的分段——v3.70.2 起它的占用额应为 0,不为 0 说明有合成正在途,或者又有预留被丢下。
- 巡检拉起的导读遇到预算满是 `retry_wait`(`error_code = tts_monthly_budget_exceeded`),每 6 小时自动重试一次,换月或调高 `tts_monthly_budget_minor` 后自己恢复,不需要逐期手工重试。强制、读者点播、手动「运行」遇到预算满仍是 `failed`,可以再发起;其中满足自动条件的单集,巡检会接手。
- `tts_receipt_conflict` 出现在授权一步:这条预留在发出之前被别的合成解除了。只有两个回执目录共用一个账本才会这样——一个库 + 一个账号只配一个 `tts_receipt_root`。
- `tts_previously_rejected` 是另一回事:这份口播稿的某一段被供应商明确拒绝过,同一份稿子不会再发。

## 分析回填(`full_analysis`)

- 全历史 `backfills/estimate` 与创建要扫全库正文算哈希,客户端会超时但服务端照常完成——超时后先 `GET /api/admin/analysis/backfills?limit=2` 看任务是否已建,别盲目重试。
- 同一时间只允许一个完整分析任务(`_active_full_job`);「补内容价值」须等「仅从未分析」结束。
- 完整回填会顺带识别历史配图(`image_insight` 用量,约占总费用三成),估算费用要算上;吞吐约每分钟 6 篇。
- `version_stale` 停在几十不归零是正常的(巡检不碰无正文行),别当成等待条件。
- 门槛校准脚本做法:容器内 `sys.path.insert(0,"/app/src")` + `create_engine("sqlite://", creator=lambda: sqlite3.connect("file:/app/data/cms_data.db?mode=ro", uri=True))`,直接调线上选篇函数,只打印计数。

## 生产库只读聚合统计

- 容器内 `docker compose exec -T backend python -` 跑脚本,`sqlite3.connect("file:<db>?mode=ro", uri=True)`(路径取 `config.settings.storage.database_url`),只打印 JSON 计数、不落文件。
- 生产代码比分支旧时,把新逻辑在本地编译成 SQL 文本(`literal_binds`)带过去;**含相关标量子查询的表达式必须嵌在 `select(ArticleRecord.id, expr)` 里整体编译**,单独编译会退化成不关联子查询(全表同值,`.correlate()` 救不回);上生产前先在本地副本上对拍脚本结果与 ORM。
- 「只读」的验证标准:主库 sha + `-wal` 文件操作前后不变,且能读到 WAL 里未 checkpoint 的数据——`PRAGMA query_only` 达不到。
- 导出的数据拷回本机由运维者本人执行,临时文件用完即删。

## 每日备份失败(issue #330 沉淀)

- 先看 `data/backups/status.json`(或管理面「存储与备份」):`status`、`error`、`last_success_at`、`consecutive_failures`、`retry_seconds`(下一次重试不早于上次尝试之后这么多秒);日志搜 `备份失败`。**容器 healthy 不代表备份在成功**——2026-10 连续失败三周、2026-11 失败 15 小时,都是别的事顺带发现的。
- `backup_insufficient_space`:余盘门槛见 [`storage-backups.md`](storage-backups.md)「余盘门槛与重试间隔」。能动的是构建缓存(`docker builder prune -f`)、`backups/` 里较旧的部署前库备份、`data/backups` 的每日归档数(`[backup] retain_local`)、日志,或扩盘。
- 其余错误码连续出现时重试间隔会拉长到最长 6 小时。修好原因后在容器里跑 `python scripts/storage_backup.py create` 立刻试一次。
- 判断「是不是备份在刷盘」:`/proc/<pid>/io` 的 `read_bytes` 与 `write_bytes` 同量级、`data/backups/` 下有修改时间很新的 `.backup-*` 目录。v3.70.2 及更早版本空间不足时每轮白拷约 2 ×(库 + 回执目录),十分钟一轮。

## 部署前后核对(Docker 路径)

- **磁盘**:worker 先做库备份再进预检,预检按整数 GB 向下取整要求每个相关文件系统 ≥ `DORAMI_DEPLOY_MIN_FREE_GB`(conf,默认 5),所以实际要留 ≥ 阈值 + 库大小 + 余量。**不足时脚本先自行回收再复测**(issue #232):悬空镜像、构建缓存超 `DORAMI_DEPLOY_BUILD_CACHE_KEEP_GB` 的部分、超 `DORAMI_DEPLOY_BACKUP_KEEP` 的部署前备份(manifest 引用的不动;手工路径同样读 conf);仍不足才 fail 并打印 `docker system df` 与 backups / data 去向——那时人工能动的是旧回滚镜像(worker 按 manifest 管)、`data/backups` 每日归档(`[backup] retain_local`)、或扩盘。每次部署开头先把构建缓存压回上限(上一次部署留下的旧中间层在此回收;成功后那次通常为 0,因旧镜像要等 worker 清理)。
- **部署后比一次余盘够不够每日备份**(issue #330):每次部署会在 `backups/` 留一份部署前库备份,预检只保证部署自己的门槛。每日备份要 `2 ×(库 + 回执目录 + 本地 blob)+ [backup] minimum_free_mb`,2026-11 外网约 5.2GB;不够时备份每十分钟报一次 `backup_insufficient_space`(日志 `dorami.backup`、`data/backups/status.json`),腾出空间后下一轮自己恢复。
- 部署成功 ≠ 静态资源可读:**部署后 curl 公网 `/fonts/*.css`、`/manifest.webmanifest`、`/brand/pwa-*.png` 看 200**,不能只看 `/api/health`(#192:`umask 077` 检出的文件 0600 进 nginx 镜像,字体 / manifest / PWA 图标 403 了四周)。顺带带 `--compressed -D -` 核对 `/assets/*.css`、`/fonts/*.css` 返回 `Content-Encoding: gzip` 与 `Cache-Control: max-age=31536000`,而 `/api/archive/v2/media/` 与翻译 SSE 流不带 `Content-Encoding`。
- **跨境客户端接入慢的分段定位**(issue #358):同一台客户端先跑默认路径与绑物理网卡(`curl --interface en0 --noproxy '*' --resolve <domain>:443:<ip>`)两组分段计时(`dns` / `connect` / `tls` / `ttfb` / `total`):若 `connect` 仅数毫秒、`remote_ip` 落在 `198.18.0.0/15` 且 `tls` 高达数秒,说明本机 Fake-IP TUN 代理接管了连接并在内部解析或代理链路上阻塞——需同时满足「域名加入 `fake-ip-filter`」与「分流规则设为 `DIRECT`」两项条件再做 A/B 对照。
- 流水线失败在 `up` 之前时系统未动、事务保留;同 target 重试复用事务且不重做备份,`gh run rerun <release run> --failed` 再批准(`gh api -X POST …/pending_deployments -F "environment_ids[]=<id>" -f state=approved`)。`gh run watch` 会因网络断提前 exit 1,别当部署失败。
- 新版 compose 的 `:?` 必填变量(`DORAMI_ARCHIVE_AUTHORITY_ID`、`DORAMI_PODCAST_INSTALLATION` / `DORAMI_PODCAST_AUTHORITY_ID`)缺了 build / config 直接拒绝;authority id 一旦设定**永不改**。
- 旧版部署脚本不认 tag 参数时先 `git fetch --tags && git checkout vX.Y.Z` 再跑新脚本(新脚本自带 fetch / checkout / re-exec)。
- `pkill -f deploy-docker.sh` 会杀掉自己的 ssh 会话(命令行含同字串),用 `pgrep -f "[d]eploy"` 写法;长命令 `nohup … > log 2>&1 < /dev/null &` 后轮询,链路抖动时直连输出会假死。

## 源静默停产的修补手法

- 列表能抓、正文退化(如 Cloudflare 对同一浏览器上下文二次导航恒 403):容器内 `docker compose exec -T backend python -` 跑项目 `PlaywrightRenderer` 逐篇取正文写 JSON 到挂载 `data/`,宿主脚本 `PUT /api/articles/{id}` 回写(改正文会自动重排分析);只有两三百字碎片的不回写。
- 写操作一律走正式 API(由后端进程串行,带 FetchRun 跟踪 / 媒体预取 / 分析入队),不直接改库——直改库的采集任务 cron 不会热注册。
- 生产 `cookie_secure=true` 时登录 cookie 带 Secure,httpx / curl 不会回发到明文 `http://127.0.0.1`:登录后抓 `Set-Cookie`,拼成显式 `Cookie` 头附到后续请求。


## 播客导读容量与来源看护（2026-12-29）

### 中文音频失败的处理

1. 先逐项检查应用配额、磁盘可用量、正在使用的暂存预留和 TTS 回执缓存。生成按单个文件允许的最大字节数预留。已有且完整的音频可复用，文字导读和原节目独立可用。
2. `podcast_audio_quota_full` 表示应用配额不足，`podcast_audio_disk_full` 表示磁盘可用空间不足。容量等待沿用 5 分钟、30 分钟、2 小时、此后 6 小时的退避，最多安排八次等待。参数错误先核对模型、音色和参数。供应商结果未决时先核对回执及费用，避免重复提交。
3. 历史补跑保持暂停。管理员确认容量恢复且已批准单集验证后，用同一幂等键重试一集。检查成品可播放、已发布文字仍在、最近失败阶段与错误码可查、重复操作未再扣费。不要手工移除带锁的暂存标记，崩溃残留按既有暂存过期策略回收。
4. 无数据库迁移。旧端可忽略扩展中的新增字段，缺少历史错误码不代表已恢复。回退前暂停生成，保留数据库、成品、回执和预留标记，恢复原应用版本。旧版本缺少生成前的容量保护，空间不足时保持暂停。

### 来源异常的处理

管理端按实际来源合并观察记录，逐任务检查上次计划运行和下次到期，留五分钟宽限。先查请求状态，再确认响应是有效订阅。登录页、伪装为 XML 的拦截页及无法解析的响应应报解析失败。有效空源和重复内容分开显示。至少连续三次无新增且超过三倍历史基准才报持续无新增，新闻简报类基准至少一周，其余至少一天。

2026-12-28 的本地单次采样中，Import AI 返回 HTTP 200 和 10 条内容，r/LocalLLaMA 日榜返回 HTTP 404。采样无法确定现网故障原因。核对生产出口、任务绑定和错误时间，再单源复跑确认。保持原频道、观察期、停用和权限配置，不以其他页面替代原源。回退可直接恢复原应用版本，运行历史与计划仍保留。
