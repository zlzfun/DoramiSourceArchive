# Docker 部署(生产推荐路径)

> 两条官方部署路径之一,**能装 Docker 就走这条**;装不了 Docker 的机器走
> [`deploy-baremetal.md`](./deploy-baremetal.md)(`deploy.sh`,uv + PM2 + 宿主 Nginx)。
>
> 2026-07 部署重构:取代「裸机 venv + PM2 + 宿主 Nginx + 服务器现场构建前端」的
> `deploy.sh` 路径(生产实测一个完整采集日 + 日报 cron 后,该路径于 v3.15.1
> 连同 `ecosystem.config.js`、ini `[nginx]` 节退役删除;v3.39.0 因「公网机不便装
> Docker」的真实场景扶正回归,与本路径并列)。动机与完整分析要点:
> 依赖版本锁定(uv.lock `--frozen`)、Playwright/Chromium 环境固化(镜像内 OS 恒为
> bookworm,宿主 OS 兼容性兜底全删)、发布原子化(整镜像切换)、重启自愈
> (`restart: unless-stopped` 取代缺失的 `pm2 save/startup`)、为迁移部署铺路
> (迁移 = 装 docker + 拷 `data/` 与 `production.ini` + `docker compose up -d`)。

## 形态

```
docker-compose.yml
├── backend  ← docker/backend.Dockerfile(python:3.12-slim-bookworm + uv 锁定依赖
│              + ffmpeg/ffprobe + playwright chromium;入口 docker/entrypoint.py:
│              ensure_migrated → taxonomy reconcile → uvicorn 0.0.0.0:8088)
└── nginx    ← docker/nginx.Dockerfile(多阶段:node 构建 frontend/dist → nginx:alpine
               + docker/nginx.conf;对外唯一端口)
```

- 数据全部在宿主 `./data`（SQLite / 图片媒体库 / Podcast 生成音频 CAS），卷挂载进 `/app/data`;
  容器无状态,可随意重建。
- `config/production.ini` 只读挂载,不进镜像(`.dockerignore` 同时兜底)。
- 批准的 Taxonomy catalog 是非机密运行时资产，随 backend 镜像复制；外网配置
  `[taxonomy] deployment = authority`，内网配置 `replica`，不可从 `role=all` 推断。
- 不再单独运行 taxonomy 安装脚本：外网由 backend 入口在迁移后自动
  reconcile，内网由 Archive Sync 从 `taxonomy.jsonl` 原子导入最新已发布版本。
- 两端均显式保持 `DORAMI_RUNTIME_ROLE=all`；Podcast stage allowlist 与稳定 installation ID
  通过环境变量注入，不从 role/hostname/container ID 推断。
- 机密经环境变量注入（`DORAMI_X_BEARER_TOKEN`、`ALIYUN_AK_*`、`NLS_*` 等），
  只放宿主环境或权限受控的项目根 `.env`，不写进 INI/镜像/版本库。
  LLM 也可用 `DORAMI_LLM_BASE_URL` / `DORAMI_LLM_API_KEY` /
  `DORAMI_LLM_MODEL` 注入，Compose 会显式传入 backend 容器。

## 用法

```bash
# 首次:准备配置(同裸机路径)
cp config/production.example.ini config/production.ini   # 改 secret / taxonomy deployment 等

# 二选一写入权限受控的 .env；installation ID 首次生成后须跨容器重建保持稳定
# 外网 all:
cat >> .env <<'EOF'
DORAMI_ARCHIVE_AUTHORITY_ID=<stable-external-archive-id>
DORAMI_PODCAST_INSTALLATION=external
DORAMI_PODCAST_AUTHORITY_ID=<stable-external-id>
ALIYUN_AK_ID=<secret>
ALIYUN_AK_SECRET=<secret>
NLS_APP_KEY=<secret>
NLS_ACCESS_TOKEN=<secret>
NLS_TOKEN_EXPIRES_AT=<provider-unix-seconds>
EOF
# 内网 all 改为自己唯一且稳定的 Archive/Podcast authority ID，
# 并改为 installation=internal；
# 处理开关、stage 和 target 会默认关闭，且内网不注入 ASR/TTS 凭据。

# 部署 / 升级:默认由 GitHub Actions 流水线在批准后经 SSH 触发(见下方「自动部署流水线」);以下是手工兜底,
# 与流水线共用同一把锁。流程:站到发布版 tag → 预检(磁盘不足先回收再复测)→ 构建 → 目标镜像只读自检 / 迁移计划 → 备份 DB → 起容器 → 健康核对 → 构建缓存压回上限
./deploy-docker.sh              # 版本号最新的发布版(一键)
./deploy-docker.sh v3.56.0      # 指定版本;回滚也是这一句(+ 恢复 backups/ 里的库备份)
./deploy-docker.sh --here       # 部署当前工作树(非发布版,联调/应急;设置 → 关于 会如实标注)

# 常用运维
docker compose logs -f backend      # 后端日志(uvicorn stdout,自动轮转 10m×3)
docker compose ps                   # 状态与健康
docker compose restart backend      # 仅重启后端
docker compose down                 # 停站(数据在宿主目录,安全)
```

对外监听默认 80,`DORAMI_HTTP_LISTEN` 可改端口(`8080`)或收进环回
(`127.0.0.1:8080`,配合外层 TLS 反代);时区默认
`Asia/Shanghai`(影响采集任务/日报的 cron 语义),`TZ` 环境变量可覆盖。
反代头信任面由 `DORAMI_FORWARDED_ALLOW_IPS` 控制(见下方「HTTPS」节)。
`./deploy-docker.sh` 的健康探针直接取 compose 解析出的 nginx 发布端口并打出来源(issue #227),不用再手动 `export`;
`/etc/dorami-deploy.conf` 的同名值须与 `.env` 一致(流水线按 conf 探测)。

## 内网部署走裸机路径(本分支的姿态差异)

内网机器 Docker 版本过低/环境受限,实测 Docker 化部署难以落地(曾试过钉
version "2.4" 的 legacy compose 兼容方案,已弃用),故走裸机路径 `./deploy.sh`。

**该路径自 v3.39.0 起是 main 上与 Docker 并列的官方路径,本分支不再本地维护**——
用法、七步流程、六道护栏、全新机与迁移一律见 [`deploy-baremetal.md`](./deploy-baremetal.md)
(该文档以**公网姿态**为默认)。本分支要做的只是姿态反转:

| 配置项 | 公网默认(文档口径) | 内网姿态 |
|---|---|---|
| `[network] disable_tls_verify` | `false` | **`true`**(出网被企业网关 MITM 重签,本分支独有开关) |
| `[network] disable_ca_bundle` | 建议 `false` | `true` |
| `[auth] cookie_secure` | `true`(走 HTTPS) | **`false`**(纯 HTTP + IP 访问) |
| `[cors] allow_origins` | 具体域名 | `*` 可用(非 HTTPS 姿态不触发启动校验的 error) |
| `[nginx] enable_ssl` | 按需 `true` | `false` |
| 镜像源 | 可选加速 | `UV_DEFAULT_INDEX` / `NPM_REGISTRY` 指向内网源 |

同步节奏:main 更新后 `git checkout master && git merge main`,部署面文件冲突
**以 main 为准**(v3.39.0 反转);本分支不合回 main。

## ini 在容器内的语义差异

| ini 节 | 容器内行为 |
|---|---|
| `[server] host/port` | **不生效**。入口固定监听 `0.0.0.0:8088`(nginx 容器经服务名 `backend` 访问);对外端口由 compose 端口映射决定 |
| `[nginx] *` | **不生效**。站点配置在 `docker/nginx.conf`(与 deploy.sh 生成版同构) |
| 其余各节 | 照常生效。`[storage]`/`[media]` 的相对路径以 `/app` 为基准；Podcast artifact root 由 Compose 显式固定为 `/app/data/podcast-artifacts`，全部落在宿主持久卷 `data/` 下 |

## 自动部署流水线(生产机侧安装,issue #102)

设计与协议见 `docs/archive/auto-deploy-plan.md`;GitHub 侧的 Environment 配置见 `docs/ops/release-process.md`「分支保护」。
生产机上要装三样东西,**都在仓库外**(`deploy-lib.sh` 会 checkout 目标 tag 换掉仓库内文件,forced command 指向的入口
与跨版本状态不能随之被换掉):

```bash
# 0. 取模板:生产工作树可能还站在没有这些文件的旧 tag 上(v3.58.2 及之前),直接从 Git 对象里取指定发布版的模板
cd /root/DoramiSourceArchive && git fetch --tags origin
REL=vX.Y.Z                                   # 第一个带流水线脚本的发布版
mkdir -p /root/bin /root/.ssh /var/lib/dorami-deploy /var/log/dorami-deploy
chmod 700 /root/bin /root/.ssh /var/lib/dorami-deploy /var/log/dorami-deploy

# 1. launcher / worker / 配置(复制出去后按需改 REPO_DIR 等;/root/bin 不必进 PATH,所有调用都用绝对路径)
git show "$REL:docker/dorami-deploy.example"        > /root/bin/dorami-deploy        && chmod 700 /root/bin/dorami-deploy
git show "$REL:docker/dorami-deploy-worker.example" > /root/bin/dorami-deploy-worker && chmod 700 /root/bin/dorami-deploy-worker
git show "$REL:docker/dorami-deploy.conf.example"   > /etc/dorami-deploy.conf        && chmod 600 /etc/dorami-deploy.conf
/root/bin/dorami-deploy-worker status                # 能读 conf、打印三份状态(全是「无」)即安装成功

# 2. 部署专用密钥(与日常运维密钥分开);私钥进 GitHub Environment secret PROD_SSH_KEY,公钥装成 forced command
ssh-keygen -t ed25519 -N '' -C deploy@github-actions -f /root/deploy_key
printf 'restrict,command="/root/bin/dorami-deploy" %s\n' "$(cat /root/deploy_key.pub)" >> /root/.ssh/authorized_keys
rm /root/deploy_key                # 私钥只留在 GitHub Secret 里

# 3. 主机公钥 → GitHub Environment variable PROD_KNOWN_HOSTS(一行)。ssh-keyscan 只采集网络对端给的 key,
#    只扫描**一次**存成文件,在这个已验证的 SSH 会话里核对该文件的指纹与主机自己的指纹一致,然后保存**同一份**文件内容
#    (核验后不要再扫一次:第二次结果不一定还是核验过的那份)
ssh-keyscan -t ed25519 <host> 2>/dev/null > /root/prod_known_hosts.txt   # 只扫这一次
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub                         # 主机自己的指纹
ssh-keygen -lf /root/prod_known_hosts.txt                                # 扫描文件的指纹,两者须相同
cat /root/prod_known_hosts.txt                                           # 相同才把这一行原样存进变量;之后 rm 该文件
```

- `restrict` 一并关掉 pty / 端口与 agent 转发 / user-rc;`from=` 不设(GitHub 托管 runner 的 IP 段数千条且每周变)。
- runner 传来的命令恰为 `<vX.Y.Z> <sha40> downgrade=<0|1> redeploy=<0|1>`,launcher 只认这个形状。
- 状态目录 `/var/lib/dorami-deploy/`:`state.json`(当前 / 上次 worker)、`in-progress.json`(切换前落盘的回滚点:上一版
  镜像的 managed tag + 事务备份)、`last-success.json`(最近一次成功,同 schema 多 `deployed_at`)、`<tag>-<sha7>.rc`、
  `closed-<txn>.json`(人工或自动关闭的事务)。日志在 `/var/log/dorami-deploy/<tag>-<sha7>.log`。
- 手工命令(绝对路径):`/root/bin/dorami-deploy-worker status` 看三份状态;`/root/bin/dorami-deploy-worker --close-in-progress`
  关闭未收口事务(恢复备份 / 放弃失败部署之后)。
- **首次安装的空机器**:`touch /var/lib/dorami-deploy/first-install.token` 才允许起空库,有任何部署证据(容器 / 备份 / managed 镜像 /
  库文件)的机器绝不起空站;令牌在事务落盘后自动消费。
- **基线从哪来**:没有 last-success 时 worker 读运行容器的构建身份(`DORAMI_BUILD_REF/SHA`,v3.56 起部署脚本烤进镜像)当基线——
  v3.60.0 首次流水线部署即如此(基线 v3.59.0,来源 container,方向 forward,`allow_downgrade` 没起作用);只有容器没有构建身份
  (更早的镜像)或没有容器时基线才是「未知」,那时须在 Run workflow 勾 `allow_downgrade`(人为确认)。
- 恢复哪份备份看代际(`in-progress` 撤销失败升级 / `last-success` 回退上次成功),见 `docs/ops/release-process.md`「回滚」。
- **磁盘回收分工**(issue #232):worker 成功后删不被 manifest 引用的 managed 镜像、`docker image prune -f`、备份按 `DORAMI_DEPLOY_BACKUP_KEEP` 计数;目标脚本每次部署开头先把构建缓存压回 `DORAMI_DEPLOY_BUILD_CACHE_KEEP_GB`(上一次部署的旧中间层此刻才无人引用),预检不足时再回收(悬空镜像 / 构建缓存 / 超保留数的备份),成功后再压一次(通常为 0);`data/backups` 每日归档只归 `config/production.ini` 的 `[backup] retain_local`。磁盘阈值 / 部署备份保留数 / 构建缓存上限三个 `DORAMI_DEPLOY_*` 键在 `/etc/dorami-deploy.conf`,手工路径也读它;成功后的缓存回收带超时(`DORAMI_DEPLOY_PRUNE_TIMEOUT_SECONDS`,默认 300),卡住只记一行不影响收口。
- 升级 launcher / worker 是显式手工步骤(重新 cp);目标 tag 的 `scripts/deploy-lib.sh` 用 `DORAMI_DEPLOY_PROTOCOL` 宣告
  契约版本,worker 不认识的版本拒绝部署。
- 手工 `./deploy-docker.sh` 与流水线共用锁 `/run/lock/dorami-deploy.lock`,互斥。
- **worker 有意 `umask 077`**(部署状态与备份只给 root 读),所以它检出的新文件 / 改动过的文件是 0600、目录 0700,构建上下文的
  权限会原样进镜像。镜像不能依赖检出时的权限:nginx 镜像在拷入前端产物之后统一 `chmod -R a+rX`(issue #192——v3.65.0 首次上线时
  自托管字体、manifest、PWA 图标因此全部 403,早年手工克隆的老文件权限正常所以没暴露);后端容器以 root 运行不受影响。
  以后让非 root 进程读新增文件的镜像,同样在镜像里放开权限。

## HTTPS

容器只做 HTTP,TLS 终止放外层,三选一:
1. 宿主继续跑一个带证书的 Nginx 全站反代到容器(`DORAMI_HTTP_LISTEN=127.0.0.1:8080` 起栈,宿主 443 → `proxy_pass http://127.0.0.1:8080`;生产即此形态,**模板见 [`docker/edge-nginx.conf.example`](../../docker/edge-nginx.conf.example)**——开启 `http2 on;`,显式 `gzip off;` 把静态 `gzip_static` 与动态 JSON 压缩统一交给容器内 nginx,并对 `/api/reader/ai/translation-jobs/events` 与 `/mcp` 关闭外层代理缓冲,避免容器内消费 `X-Accel-Buffering` 后外层积压流式事件);
2. 云厂商 LB/CDN 终止 TLS;
3. 在 compose 里加一个 caddy 服务自动签发(将来需要再加)。
启用 HTTPS 后记得把 ini `[auth] cookie_secure = true`(启动安全校验的生产姿态随之生效)。升级既有宿主边缘配置时先看 `nginx -v` 实际版本:1.25.1+ 使用模板里的独立 `http2 on;`,更早版本(如 Ubuntu 24.04 官方源 1.24.0)**修改已有的 `listen 443 ssl default_server;` 行为 `listen 443 ssl http2 default_server;` 并删除独立的 `http2 on;` 行**(勿新增第二条 `listen 443`),随后执行 `nginx -t && nginx -s reload`,并用 `curl -sSI --http2 https://<external-domain>/` 核对协商出 `HTTP/2`。

### 代理头信任面(issue #172)

该 bug 由两处叠加而成,缺一不可:

1. **容器内 nginx 覆盖了协议**:它只监听 80,`$scheme` 恒为 `http`,而反代头原本直写
   `proxy_set_header X-Forwarded-Proto $scheme;` —— 外层边缘透传进来的正确 `https` 在这一跳被踩掉。
   现改为 `map $http_x_forwarded_proto $dorami_forwarded_proto`(见 [`docker/nginx.conf`](../../docker/nginx.conf)):
   默认透传上游值,**仅当上游未给**(直连容器端口、无边缘)时才回落 `$scheme`;
2. **容器内 uvicorn 不信任 nginx 容器**:uvicorn 的直接客户端是 **nginx 容器**,不是浏览器,它的源 IP
   落在 compose 默认 bridge 网段(典型 `172.x`),不在 uvicorn 的默认白名单 `127.0.0.1` 里。默认值下
   `ProxyHeadersMiddleware` 会整段跳过,`request.base_url` 与 `scope["scheme"]` 在 HTTPS 部署下恒为 `http`。
   同一原因也让「谁是真的客户端 IP」丢失:nginx 已发的 `X-Forwarded-For` 不会被采信。

所以 `docker-compose.yml` 显式注入信任面,`docker/entrypoint.py` 把它交给 `uvicorn.run(forwarded_allow_ips=...)`:

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `DORAMI_FORWARDED_ALLOW_IPS` | `127.0.0.1,172.16.0.0/12` | 逗号分隔的 IP / CIDR 白名单;只有这些来源发的 `X-Forwarded-*` 才被采信 |

- `127.0.0.1` 是 uvicorn 的原默认值,保留它是因为方案 1(站点收进环回)时经宿主 `curl` 直连的请求也来自它;
- `172.16.0.0/12` 覆盖 docker 默认 bridge 池。**若 daemon 配了自定义 `bip`(网段可能落在该区间外)**,
  用 `DORAMI_FORWARDED_ALLOW_IPS` 覆盖成实际网段(可多项,逗号分隔);
- 容器内 nginx 是唯一入口、backend 不发布宿主端口,故这份白名单不构成公网伪造面;
  反过来**不要**图省事写成 `*`——那等于信任任意来源声明的协议与客户端 IP。
  注意两处白名单语义不同:nginx 的 `map` 只知道「上游有没有声明协议」,真正决定采信与否的是 uvicorn 这份来源白名单。
- 裸机路径不受影响:那里 nginx 与后端同机,源 IP 就是 `127.0.0.1`,本就在白名单内。

改动由 [`tests/test_forwarded_proto.py`](../../tests/test_forwarded_proto.py) 守卫:配置面(compose 默认值与进程默认值同源)、
nginx 透传面(map 存在、两处反代都不再直写 `$scheme`)、行为面(真实 socket 上受信/不受信来源的 `scheme` 与客户端 IP),
以及端到端断言(受信来源 + `X-Forwarded-Proto: https` 时 `/api/mcp/status` 导出的地址必须是 `https://…`)。

## 全新服务器部署(含迁移)

```bash
# 1. 装 Docker(Ubuntu 走发行版仓库即可;内存 ≤2G 的小机先确认有 swap)
apt-get install -y docker.io docker-compose-v2 && systemctl enable --now docker

# 2. 取代码 + 配置
git clone https://github.com/zlzfun/DoramiSourceArchive.git && cd DoramiSourceArchive
cp config/production.example.ini config/production.ini
#    必改:[auth] secret(长随机串)、admin_users/user_users 首启种子密码;
#    走 HTTPS 边缘则 cookie_secure = true

# 3.(迁移场景)搬数据——LLM 配置、X token、账号、订阅、采集游标全在 DB 的
#    运行时 KV 里,拷 data/ 即全部带走,无需在新机重配:
#    老机先 docker compose stop backend(静止 WAL),再整目录拷:
#    rsync -a old:/root/DoramiSourceArchive/data/ ./data/
#    全新空库则跳过本步(首启自动建库+种子账号,LLM/X 到管理面重配)

# 4. 写 .env：先选择本机 Podcast 拓扑，再选择监听形态
cat > .env <<'EOF'
DORAMI_ARCHIVE_AUTHORITY_ID=<stable-external-or-internal-archive-id>
DORAMI_PODCAST_INSTALLATION=<external-or-internal>
DORAMI_PODCAST_AUTHORITY_ID=<stable-external-or-internal-id>
# 只有 external 节点注入 ALIYUN_AK_ID / ALIYUN_AK_SECRET / NLS_*。
DORAMI_HTTP_LISTEN=127.0.0.1:8080
EOF

# 如需偏离默认处理链，再在 .env 中设置 DORAMI_PODCAST_ALLOWED_STAGES。
#    A:上例为外层有 TLS 边缘(推荐,生产即此)
#    (然后照下方「HTTPS」节配宿主 Nginx/Caddy + 证书)
#    B:纯 HTTP 直出则不写 .env,容器 nginx 直接占 80

# 5. 构建 + 起站 + 健康验证一条龙
./deploy-docker.sh
```

迁移收尾:老机 `docker compose down`(或 PM2 时代 `pm2 delete`),DNS 切到新机。
数据只有 `data/` 一个目录 + `production.ini` 一个文件；生成音频目录
`data/podcast-artifacts` 与数据库必须作为同一恢复点一起备份/迁移。仅恢复数据库会留下
缺失的中文精简音频，仅恢复 CAS 会产生孤儿文件；原节目音频不在这份备份中。

## Podcast 音频部署检查

- backend 镜像通过 Debian `ffmpeg` 包同时提供 `ffmpeg`/`ffprobe`，并在同一 apt layer 清理索引。
- Compose 将 `DORAMI_PODCAST_ARTIFACT_ROOT_DIR` 固定在持久卷内的
  `/app/data/podcast-artifacts`；这里只持久保存生成的中文精简音频，不缓存原节目。
- 默认 `total_quota_mb=0`，不人为设置固定业务硬上限；如需租户级容量边界，再按卷容量
  配置正数。`minimum_free_mb` 默认 1024 MiB，始终作为磁盘安全余量。启动会自动清理
  过期上传临时文件和无引用且过宽限期的孤儿 blob，绝不会
  删除数据库仍引用的音频；管理端统计中的 `storage_pressure` 必须保持为 false。
- 外网默认开启完整 Podcast 处理链并注入 ASR/TTS secret；内网默认关闭处理且不注入
  供应商凭据；两端 role 都是 `all`。显式 `DORAMI_PODCAST_*` 覆盖优先。
- 外网 ASR 把 RSS enclosure 原地址直接交给阿里云。后端仅在本地 staging 做媒体校验，
  校验结束删除原始字节并持久化轻量 `source_media_snapshot`；无需原音频公网回源路由。
- 升级前备份整个 `data/`，升级后至少验证 `ffmpeg -version`、`ffprobe -version`、
  artifact 管理统计和一条已发布音频的 `HEAD`/Range 请求。普通页面访问不得产生 provider 调用。

## PM2 裸机路径(退役 → v3.39.0 扶正回归)

生产已于 2026-07-22 完成同机切换(v3.15),观察一个完整采集日 + 日报 cron 正常后,
v3.15.1 删除了 `deploy.sh` / `ecosystem.config.js` 与 ini `[nginx]` 节;切换前的
DB 热备与 nginx 旧站点配置在生产机 `/root/backups/`。

删除期间该路径在 intranet 分支为内网环境(Docker 过旧不可用)复活并持续维护,
2026-08 出现「公网机不便装 Docker」的场景后回迁 main,现为并列的第二条官方路径 ——
用法与护栏见 [`deploy-baremetal.md`](./deploy-baremetal.md)。

## 网络受限环境

- PyPI / npm 镜像:见 `docker-compose.yml` 两个 build args 注释(`PIP_INDEX` / `NPM_REGISTRY`)。
- torch 恒走 PyTorch 官方 CPU 索引(`UV_TORCH_BACKEND=cpu`),体积从 CUDA 版数 GB 降到数百 MB;
  该索引若不可达,在 backend.Dockerfile 里按注释换 `--extra-index-url` 方案。
- Docker Hub 拉不动基础镜像时,配置 daemon 的 registry mirror。

## RAG(已退役)

向量/RAG 子系统已于 v3.31 退役清仓(方案与来龙去脉见 `docs/archive/rag-retirement-plan.md`):
compose 的 `--profile rag` 服务组(chroma + TEI)、镜像 `WITH_RAG` 构建分支与
`docker/requirements-rag.txt` 均已删除。检索由 SQLite FTS5 承担,无独立服务、无额外内存需求;
问答走「LLM 计划检索 + FTS5」两段式(算力在外部 LLM API 侧)。考古看 git 历史(tag v3.30.0 之前)。
