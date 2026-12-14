// 设置 → MCP 接入 / Agent 技能包的单一事实来源（issue #362 Wave 3，与 src/mcp_server.py 对账）。
// 纯函数、零 React 依赖，由 frontend/test/mcpTools.test.mjs 与 tests/test_mcp.py 双端核验：
//   · 13 个 MCP 工具与 4 个 MCP Prompt 一条不多一条不少；
//   · 每个工具与 Prompt 的必填/可选参数及顺序与 @mcp.tool / @mcp.prompt 函数签名严格一致；
//   · 工具分组与后端鉴权作用域（_resolve_feed_identity / _resolve_subscription_scope / _resolve_actual_subscriptions）
//     及交付计量通道（mcp:<tool_name> → GROUP_MCP）严格对账；
//   · 设置弹窗内明文令牌会话状态机、桌面/编码 Agent 配置生成（入库安全的 .mcp.json 环境变量模板、
//     无磁盘明文残留的 Codex TOML + 独立环境变量命令、本机用户级 Claude CLI / Cursor / OpenCode / URL）
//     与基于 API_BASE_URL + mktemp 的技能安装命令统一在此维护。

export const MCP_TOKEN_PLACEHOLDER = 'dfeed_你的令牌';
export const PUBLIC_SKILL_SUBPATH = '/public/skill/daily-brief';
export const PUBLIC_SKILL_PATH = `/api${PUBLIC_SKILL_SUBPATH}`;

// 按取数范围分三组，组头挂范围签（与「聚合接口」FeedTokenSection 的 .ep-group 同一语法）。
export const MCP_TOOL_GROUPS = [
  {
    key: 'personal',
    label: '个人偏好与早报',
    scope: 'personal',
    tools: [
      {
        name: 'get_my_preferences',
        desc: '读取订阅清单、兴趣标签、自定义语义兴趣与今日早报就绪状态。',
        requiredParams: [],
        optionalParams: ['subscription_token'],
        auth: 'feed_token',
      },
      {
        name: 'get_personal_brief',
        desc: '纯只读获取指定日期已编排的个人定制早报，支持按板块或通道过滤。',
        requiredParams: [],
        optionalParams: ['report_date', 'section', 'subscription_token'],
        auth: 'feed_token',
      },
      {
        name: 'query_interest_matches',
        desc: '跨全站公开可见源检索近期命中个人兴趣标签与自定义兴趣的内容及依据。',
        requiredParams: [],
        optionalParams: ['tag_codes', 'include_custom', 'days', 'min_score', 'sort_by', 'limit', 'subscription_token'],
        auth: 'feed_token',
      },
      {
        name: 'list_favorites',
        desc: '按内容形态、来源或多关键词并集浏览与检索个人收藏夹。',
        requiredParams: [],
        optionalParams: ['shape', 'source_id', 'search', 'queries', 'limit', 'skip', 'subscription_token'],
        auth: 'feed_token',
      },
    ],
  },
  {
    key: 'global',
    label: '全站热点与精选',
    scope: 'all',
    tools: [
      {
        name: 'list_sources',
        desc: '列出平台全部可见来源与形态，携带令牌时标注已订阅状态。',
        requiredParams: [],
        optionalParams: ['subscription_token'],
        auth: 'optional_token',
      },
      {
        name: 'get_hot_events',
        desc: '获取全站多源印证归并后的热点事件榜与代表报道。',
        requiredParams: [],
        optionalParams: ['window_hours', 'limit', 'include_members', 'subscription_token'],
        auth: 'feed_token',
      },
      {
        name: 'get_event_detail',
        desc: '按 event_id 获取单起热点事件的全部报道、前序脉络与后续进展。',
        requiredParams: ['event_id'],
        optionalParams: ['window_hours', 'subscription_token'],
        auth: 'feed_token',
      },
      {
        name: 'get_curated_digest',
        desc: '读取公共 AI 资讯日报（daily_brief）或 GitHub 本周精选（trending_picks）。',
        requiredParams: [],
        optionalParams: ['flow', 'edition_key', 'subscription_token'],
        auth: 'feed_token',
      },
    ],
  },
  {
    key: 'subscribed',
    label: '订阅检索与播客',
    scope: 'subscribed',
    tools: [
      {
        name: 'browse_articles',
        desc: '按来源、内容类型、标签、评分下限与日期区间过滤浏览内容（含双评分与 AI 摘要）。',
        requiredParams: [],
        optionalParams: [
          'source_id',
          'content_type',
          'kind',
          'tag_code',
          'min_score',
          'sort_by',
          'publish_date_start',
          'publish_date_end',
          'has_content',
          'limit',
          'skip',
          'subscription_token',
        ],
        auth: 'subscription_token',
      },
      {
        name: 'search_articles',
        desc: '支持多关键词中英并集、bm25 相关性排序与短词补召回的全文搜索。',
        requiredParams: [],
        optionalParams: [
          'query',
          'queries',
          'top_k',
          'content_type',
          'kind',
          'tag_code',
          'min_score',
          'sort_by',
          'source_id',
          'publish_date_gte',
          'publish_date_lte',
          'subscription_token',
        ],
        auth: 'subscription_token',
      },
      {
        name: 'get_article',
        desc: '按 ID 获取单篇可交付正文（受限论文返回摘要）、双评分、AI 摘要、标签与扩展元数据。',
        requiredParams: ['article_id'],
        optionalParams: ['subscription_token'],
        auth: 'subscription_token',
      },
      {
        name: 'get_rag_context',
        desc: '全文检索并组装含评分、AI 摘要与命中关键词邻文的提示词上下文串。',
        requiredParams: [],
        optionalParams: [
          'query',
          'queries',
          'top_k',
          'max_chars',
          'content_type',
          'kind',
          'tag_code',
          'min_score',
          'source_id',
          'publish_date_gte',
          'publish_date_lte',
          'context_separator',
          'subscription_token',
        ],
        auth: 'subscription_token',
      },
      {
        name: 'search_podcast_transcripts',
        desc: '检索已发布播客原稿的受限片段窗口（单集 ≤3 段 × 800 字）与 AI 速读。',
        requiredParams: [],
        optionalParams: [
          'query',
          'queries',
          'source_id',
          'publish_date_gte',
          'publish_date_lte',
          'top_k',
          'subscription_token',
        ],
        auth: 'subscription_token',
      },
    ],
  },
];

export const MCP_TOOLS = MCP_TOOL_GROUPS.flatMap((group) =>
  group.tools.map((tool) => ({
    ...tool,
    groupKey: group.key,
    channel: tool.auth === 'optional_token' ? null : `mcp:${tool.name}`,
  })),
);

export const MCP_PROMPTS = [
  {
    name: 'what_i_care_about',
    desc: '结合兴趣标签、自定义兴趣与今日个人早报，汇总近期匹配你兴趣的 AI 资讯。',
    requiredParams: [],
    optionalParams: ['days'],
  },
  {
    name: 'today_brief',
    desc: '生成今日早报（个人早报 + 公共日报 + 重大事件）或指定历史日期的定界日报简报。',
    requiredParams: [],
    optionalParams: ['report_date'],
  },
  {
    name: 'hot_events',
    desc: '盘点近期全站多源印证的 AI 热点事件榜、演进脉络与代表报道。',
    requiredParams: [],
    optionalParams: ['window_hours'],
  },
  {
    name: 'topic_deep_dive',
    desc: '围绕指定技术专题联合检索高分文章、学术论文、热点事件与播客原稿片段。',
    requiredParams: ['topic'],
    optionalParams: ['days'],
  },
];

// 桌面与编码 Agent 接入格式（严格按各客户端真实协议与凭据安全边界划分）：
// - cli: Claude Code 本机用户级（--scope user 写入 ~/.claude.json，不进项目仓库）；
// - claude_project: Claude Code 项目共享 .mcp.json（固定使用 ${DORAMI_TOKEN} 环境变量引用，绝不把个人真令牌写进可提交文件）；
// - cursor: Cursor 本机配置（~/.cursor/mcp.json）；
// - codex: Codex CLI / Desktop（纯 TOML 配置写入 ~/.codex/config.toml 不留明文注释，环境变量命令单独复制执行）；
// - opencode: OpenCode（opencode.json mcp remote 结构）；
// - url: 原始 Streamable HTTP 端点 + Bearer 凭据头（Claude Desktop 自定义连接器 / Claude.ai / 通用客户端）。
export const MCP_CLIENT_FORMATS = [
  {
    key: 'cli',
    label: 'Claude CLI',
    copyLabel: 'Claude CLI 命令',
    targets: ['Claude Code (本机用户级)'],
  },
  {
    key: 'claude_project',
    label: '.mcp.json',
    copyLabel: '.mcp.json 配置',
    secondaryCopyLabel: '环境变量命令',
    targets: ['Claude Code (项目 .mcp.json)'],
  },
  {
    key: 'cursor',
    label: 'Cursor',
    copyLabel: 'Cursor 配置',
    targets: ['Cursor (~/.cursor/mcp.json)'],
  },
  {
    key: 'codex',
    label: 'Codex',
    copyLabel: 'Codex TOML 配置',
    secondaryCopyLabel: '环境变量命令',
    targets: ['Codex CLI', 'Codex Desktop'],
  },
  {
    key: 'opencode',
    label: 'OpenCode',
    copyLabel: 'OpenCode 配置',
    targets: ['OpenCode'],
  },
  {
    key: 'url',
    label: 'URL',
    copyLabel: 'MCP 端点',
    secondaryCopyLabel: 'Authorization 请求头',
    targets: ['Claude Desktop 自定义连接器', 'Claude.ai', 'Streamable HTTP 客户端'],
  },
];

export const SKILL_TARGETS = [
  { key: 'claude', label: 'Claude Code', dir: '~/.claude/skills/' },
  { key: 'codex', label: 'Codex', dir: '~/.codex/skills/' },
  { key: 'cursor', label: 'Cursor', dir: '~/.cursor/skills/' },
];

export function mcpToolScopeLabel(group, adminScope = false) {
  if (group.scope === 'personal') return '个人账户与公开内容';
  if (group.scope === 'subscribed') return adminScope ? '全站可见平台来源' : '已订阅来源';
  return '全站公开内容';
}

export function formatMcpParams(item) {
  const parts = [
    ...(item.requiredParams || []),
    ...(item.optionalParams || []).map((name) => `${name}?`),
  ];
  return parts.length > 0 ? parts.join(', ') : '（无参数）';
}

// POSIX Shell 单引号字面量转义：杜绝 $、`、!、空格或引号在终端粘贴时被展开。
export function shellSingleQuote(value) {
  return `'${String(value ?? '').replaceAll("'", "'\\''")}'`;
}

export function sanitizeMcpUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl || /[\s\p{Cc}]/u.test(rawUrl)) {
    throw new Error('MCP 端点 URL 非法（不得为空或包含空白、换行与控制字符）');
  }
  return rawUrl;
}

function tomlDoubleQuote(value) {
  const clean = sanitizeMcpUrl(value);
  return `"${clean.replaceAll('\\', '\\\\').replaceAll('"', '\\"')}"`;
}

export function effectiveMcpToken(plainToken = '') {
  const trimmed = String(plainToken ?? '').trim();
  return trimmed || MCP_TOKEN_PLACEHOLDER;
}

/**
 * 解析 API 根地址（兼容同源相对路径 `/api` 与跨源绝对地址 `https://api.example/api`）。
 */
export function resolveApiRoot(apiBaseUrl = '/api', locationOrigin = '') {
  const raw = String(apiBaseUrl || '/api').trim();
  if (/^https?:\/\//i.test(raw)) {
    return raw.replace(/\/+$/, '');
  }
  const orig = String(locationOrigin ?? '').trim().replace(/\/+$/, '');
  const pathPart = raw.startsWith('/') ? raw : `/${raw}`;
  return `${orig}${pathPart}`.replace(/\/+$/, '');
}

/**
 * 判定后端 `/api/mcp/status` 是否已返回经过确认的有效绝对 HTTP(S) MCP 端点地址：
 * 直接检查原始字符串（不做前置 trim 掩盖首尾空白或换行），拒绝任何空白字符、Unicode Cc 控制字符（含 U+0085）、
 * 相对路径 `/mcp`、非 HTTP(S) 协议如 `ftp://` 或无主机名的畸形地址。
 */
export function isConfirmedMcpEndpoint(statusUrl) {
  if (typeof statusUrl !== 'string' || !statusUrl) return false;
  if (/[\s\p{Cc}]/u.test(statusUrl)) return false;
  if (!/^https?:\/\//i.test(statusUrl)) return false;
  try {
    const parsed = new URL(statusUrl);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

/**
 * 解析可靠 MCP 端点：优先采用后端 `/api/mcp/status` 返回的已确认 `statusUrl`，
 * 状态尚未返回或未通过校验时仅作展示占位推导（绝不盲退到 127.0.0.1:8088，且确认前禁用复制）。
 */
export function resolveMcpEndpointUrl(statusUrl, apiBaseUrl = '/api', locationOrigin = '') {
  if (isConfirmedMcpEndpoint(statusUrl)) {
    return statusUrl;
  }
  const apiRoot = resolveApiRoot(apiBaseUrl, locationOrigin);
  const serviceRoot = apiRoot.replace(/\/api$/i, '');
  return `${serviceRoot}/mcp`;
}

export function buildExportTokenCommand(plainToken = '') {
  const token = effectiveMcpToken(plainToken);
  return `export DORAMI_TOKEN=${shellSingleQuote(token)}`;
}

/**
 * 生成指定客户端的主配置文本（主框）与可选辅助凭据文本（次框，如环境变量命令或请求头）。
 * - `claude_project` 始终在 `.mcp.json` 中写 `Bearer ${DORAMI_TOKEN}`，杜绝个人令牌随仓库提交泄露；
 * - `codex` 的主框仅输出不含令牌的纯 TOML，环境变量导出命令单独放在 `secondaryText`。
 */
export function buildMcpClientBundle(kind, mcpUrl, plainToken = '') {
  const url = sanitizeMcpUrl(mcpUrl);
  const token = effectiveMcpToken(plainToken);

  if (kind === 'url') {
    return {
      primaryText: url,
      secondaryText: `Authorization: Bearer ${token}`,
    };
  }
  if (kind === 'cli') {
    return {
      primaryText: [
        'claude mcp add --scope user --transport http',
        `dorami-archive ${shellSingleQuote(url)}`,
        `--header ${shellSingleQuote(`Authorization: Bearer ${token}`)}`,
      ].join(' \\\n  '),
      secondaryText: '',
    };
  }
  if (kind === 'claude_project') {
    return {
      primaryText: JSON.stringify(
        {
          mcpServers: {
            'dorami-archive': {
              type: 'http',
              url,
              headers: { Authorization: 'Bearer ${DORAMI_TOKEN}' },
            },
          },
        },
        null,
        2,
      ),
      secondaryText: buildExportTokenCommand(token),
    };
  }
  if (kind === 'codex') {
    return {
      primaryText: [
        '# ~/.codex/config.toml',
        '[mcp_servers.dorami-archive]',
        `url = ${tomlDoubleQuote(url)}`,
        'bearer_token_env_var = "DORAMI_TOKEN"',
      ].join('\n'),
      secondaryText: buildExportTokenCommand(token),
    };
  }
  if (kind === 'opencode') {
    return {
      primaryText: JSON.stringify(
        {
          mcp: {
            'dorami-archive': {
              type: 'remote',
              url,
              enabled: true,
              headers: { Authorization: `Bearer ${token}` },
            },
          },
        },
        null,
        2,
      ),
      secondaryText: '',
    };
  }
  // 默认: cursor (~/.cursor/mcp.json)
  return {
    primaryText: JSON.stringify(
      {
        mcpServers: {
          'dorami-archive': {
            url,
            headers: { Authorization: `Bearer ${token}` },
          },
        },
      },
      null,
      2,
    ),
    secondaryText: '',
  };
}

export function buildMcpClientConfig(kind, mcpUrl, plainToken = '') {
  return buildMcpClientBundle(kind, mcpUrl, plainToken).primaryText;
}

export function buildSkillDownloadUrl(apiBaseUrl = '/api', locationOrigin = '') {
  const apiRoot = resolveApiRoot(apiBaseUrl, locationOrigin);
  return `${apiRoot}${PUBLIC_SKILL_SUBPATH}`;
}

export function buildSkillInstallCommand(apiBaseUrl = '/api', locationOrigin = '', targetKey = 'claude') {
  const target = SKILL_TARGETS.find((item) => item.key === targetKey) || SKILL_TARGETS[0];
  const downloadUrl = buildSkillDownloadUrl(apiBaseUrl, locationOrigin);
  // 子 Shell + mktemp + EXIT trap：并发安装互不串包，失败或退出自动清理临时文件；target.dir 保持引号外供 bash/zsh 展开 ~。
  return [
    `(tmp="$(mktemp -t dorami-skill.XXXXXX)"`,
    `trap 'rm -f "$tmp"' EXIT`,
    `curl -fsSL ${shellSingleQuote(downloadUrl)} -o "$tmp"`,
    `mkdir -p ${target.dir} && unzip -oq "$tmp" -d ${target.dir})`,
  ].join(' && \\\n  ');
}

// ── 设置柜会话内明文令牌与跨分区轮换状态机（由 SettingsModal 单点持有，同一会话一次仅允许一个轮换请求） ──

export function createEmptySessionTokenState(epoch = 0, username = '', issueSeq = 0) {
  return {
    epoch,
    issueSeq,
    username: String(username || ''),
    token: '',
    tokenPreview: '',
    revealed: false,
    rotating: false,
    activeRotateId: 0,
  };
}

export function resetSessionTokenState(prev, username = '') {
  const nextEpoch = (prev?.epoch || 0) + 1;
  const nextIssueSeq = (prev?.issueSeq || 0) + 1;
  return createEmptySessionTokenState(nextEpoch, username, nextIssueSeq);
}

/**
 * 渲染期同步投影：当弹窗已关闭或传入的当前账号与状态归属账号不一致时（例如换号后的第一次 React 渲染提交、
 * useEffect 尚未运行前），立即对子组件屏蔽上一账号/上一会话的明文令牌与轮换中状态。
 */
export function projectVisibleSessionToken(state, { isOpen, currentUsername }) {
  const activeUser = String(currentUsername || '');
  if (!isOpen || !state || !activeUser || state.username !== activeUser) {
    return createEmptySessionTokenState(
      (state?.epoch || 0) + 1,
      activeUser,
      (state?.issueSeq || 0) + 1,
    );
  }
  return state;
}

export function beginSessionTokenRotation(prev, { rotateId, isOpen, currentUsername }) {
  const activeUser = String(currentUsername || '');
  if (!isOpen || !activeUser || !Number.isInteger(rotateId) || rotateId <= 0) {
    return prev;
  }
  const base = projectVisibleSessionToken(prev, { isOpen, currentUsername: activeUser });
  if (base.rotating) return base;
  return {
    ...base,
    rotating: true,
    activeRotateId: rotateId,
  };
}

export function finishSessionTokenRotation(prev, { epoch, rotateId, username } = {}) {
  if (!prev) return prev;
  if (!Number.isInteger(rotateId) || rotateId <= 0 || prev.activeRotateId !== rotateId) {
    return prev;
  }
  if (prev.epoch !== epoch || prev.username !== String(username || '')) return prev;
  if (!prev.rotating) return prev;
  return {
    ...prev,
    rotating: false,
  };
}

export function applyIssuedSessionToken(prev, payload, { isOpen, currentUsername }) {
  if (!isOpen || !prev) return prev;
  if (!payload?.token) return prev;
  if (!Number.isInteger(payload.rotateId) || payload.rotateId <= 0) return prev;
  const activeUser = String(currentUsername || '');
  if (!activeUser || String(payload.username || '') !== activeUser) {
    return prev;
  }
  const base = projectVisibleSessionToken(prev, { isOpen, currentUsername: activeUser });
  if (payload.epoch !== base.epoch) return prev;
  if (!base.rotating || payload.rotateId !== base.activeRotateId) {
    return base;
  }
  const nextIssueSeq = Number.isInteger(payload.issueSeq)
    ? payload.issueSeq
    : (base.issueSeq || 0) + 1;
  return {
    ...base,
    rotating: false,
    issueSeq: nextIssueSeq,
    token: String(payload.token),
    tokenPreview: String(payload.tokenPreview || ''),
    revealed: true,
  };
}

export function setSessionTokenRevealed(prev, revealed) {
  if (!prev?.token) return prev;
  return { ...prev, revealed: Boolean(revealed) };
}

export function reconcileSessionTokenWithServer(prev, serverStatus, reqMeta = {}) {
  if (!prev?.token) return prev;
  const { reqEpoch, reqIssueSeq, currentUsername } = reqMeta || {};
  if (reqEpoch !== undefined && reqEpoch !== prev.epoch) return prev;
  if (reqIssueSeq !== undefined && reqIssueSeq !== prev.issueSeq) return prev;
  if (currentUsername !== undefined && String(currentUsername || '') !== prev.username) {
    return prev;
  }
  if (!serverStatus || serverStatus.exists === false) {
    return { ...prev, token: '', tokenPreview: '', revealed: false };
  }
  if (
    prev.tokenPreview &&
    serverStatus.token_preview &&
    serverStatus.token_preview !== prev.tokenPreview
  ) {
    return { ...prev, token: '', tokenPreview: '', revealed: false };
  }
  return prev;
}
