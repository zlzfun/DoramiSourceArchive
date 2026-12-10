// 设置 → MCP 接入 / Agent 技能包的单一事实来源（issue #362 Wave 3，与 src/mcp_server.py 对账）。
// 纯函数、零 React 依赖，由 frontend/test/mcpTools.test.mjs 直接对照后端 Python 源码逐项核验：
//   · 13 个 MCP 工具与 4 个 MCP Prompt 一条不多一条不少；
//   · 每个工具与 Prompt 的必填/可选参数及顺序与 @mcp.tool / @mcp.prompt 函数签名严格一致；
//   · 工具分组与后端鉴权作用域（_resolve_feed_identity / _resolve_subscription_scope / _resolve_actual_subscriptions）
//     及交付计量通道（mcp:<tool_name> → GROUP_MCP）严格对账；
//   · 桌面/编码 Agent（Claude Code CLI / Claude Desktop & Cursor JSON / Codex TOML / OpenCode / URL）配置生成与
//     公开技能包下载/终端一键解压命令统一在此生成，支持同次设置会话内自动带入刚签发的明文 dfeed_ 令牌。

export const MCP_TOKEN_PLACEHOLDER = 'dfeed_你的令牌';
export const PUBLIC_SKILL_PATH = '/api/public/skill/daily-brief';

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
        desc: '按内容形态、来源或关键词浏览与检索个人收藏夹。',
        requiredParams: [],
        optionalParams: ['shape', 'source_id', 'search', 'limit', 'skip', 'subscription_token'],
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
        desc: '按 ID 获取单篇完整正文、双评分、AI 摘要、标签与扩展元数据。',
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
    desc: '获取今日（或指定历史日期）的个人定制早报、公共日报与重大事件结构化简报。',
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

// 桌面与编码 Agent 优先接入格式：
// - cli: Claude Code 一行命令直装（claude mcp add --transport http）；
// - claude: mcpServers 标准 JSON（Claude Desktop / Cursor / Claude Code .mcp.json / Windsurf / Cline）；
// - codex: Codex CLI & Desktop TOML（~/.codex/config.toml + 环境变量）；
// - opencode: OpenCode JSON（opencode.json mcp 键）；
// - url: 原始 Streamable HTTP 地址。
export const MCP_CLIENT_FORMATS = [
  {
    key: 'cli',
    label: 'Claude CLI',
    copyLabel: 'Claude CLI 命令',
    targets: ['Claude Code'],
  },
  {
    key: 'claude',
    label: 'Claude / Cursor',
    copyLabel: '客户端配置',
    targets: ['Claude Desktop', 'Cursor', 'Claude Code (.mcp.json)', 'Windsurf', 'Cline'],
  },
  {
    key: 'codex',
    label: 'Codex',
    copyLabel: 'Codex 配置',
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
    targets: ['Claude.ai Projects', 'streamable-HTTP 客户端'],
  },
];

export const SKILL_TARGETS = [
  { key: 'claude', label: 'Claude Code', dir: '~/.claude/skills/' },
  { key: 'codex', label: 'Codex', dir: '~/.codex/skills/' },
  { key: 'cursor', label: 'Cursor', dir: '~/.cursor/skills/' },
];

export function mcpToolScopeLabel(group, adminScope = false) {
  if (group.scope === 'personal') return '个人账户与公开内容';
  if (group.scope === 'subscribed') return adminScope ? '全站公开内容' : '已订阅来源';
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

function tomlDoubleQuote(value) {
  return `"${String(value ?? '').replaceAll('\\', '\\\\').replaceAll('"', '\\"')}"`;
}

export function effectiveMcpToken(plainToken = '') {
  const trimmed = String(plainToken ?? '').trim();
  return trimmed || MCP_TOKEN_PLACEHOLDER;
}

export function buildMcpClientConfig(kind, mcpUrl, plainToken = '') {
  const url = String(mcpUrl ?? '').trim();
  const token = effectiveMcpToken(plainToken);
  if (kind === 'url') {
    return url;
  }
  if (kind === 'cli') {
    return `claude mcp add --transport http dorami-archive ${shellSingleQuote(url)} --header ${shellSingleQuote(`Authorization: Bearer ${token}`)}`;
  }
  if (kind === 'opencode') {
    return JSON.stringify(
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
    );
  }
  if (kind === 'codex') {
    const safeEnvVal = /^[A-Za-z0-9_\-\u4e00-\u9fff]+$/.test(token) ? token : shellSingleQuote(token);
    return [
      '# ~/.codex/config.toml',
      '[mcp_servers.dorami-archive]',
      `url = ${tomlDoubleQuote(url)}`,
      'bearer_token_env_var = "DORAMI_TOKEN"',
      `# 令牌放环境变量: export DORAMI_TOKEN=${safeEnvVal}`,
    ].join('\n');
  }
  return JSON.stringify(
    {
      mcpServers: {
        'dorami-archive': {
          type: 'http',
          url,
          headers: { Authorization: `Bearer ${token}` },
        },
      },
    },
    null,
    2,
  );
}

export function buildSkillDownloadUrl(origin = '') {
  const cleanOrigin = String(origin ?? '').trim().replace(/\/+$/, '');
  return cleanOrigin ? `${cleanOrigin}${PUBLIC_SKILL_PATH}` : PUBLIC_SKILL_PATH;
}

export function buildSkillInstallCommand(origin = '', targetKey = 'claude') {
  const target = SKILL_TARGETS.find((item) => item.key === targetKey) || SKILL_TARGETS[0];
  const downloadUrl = buildSkillDownloadUrl(origin);
  // target.dir 以 ~/ 开头，保留在引号外供 bash/zsh 展开用户主目录；URL 用单引号包裹避免特殊字符干扰。
  return [
    `curl -fsSL ${shellSingleQuote(downloadUrl)} -o /tmp/dorami-daily-brief.zip`,
    `mkdir -p ${target.dir} && unzip -oq /tmp/dorami-daily-brief.zip -d ${target.dir}`,
  ].join(' && \\\n  ');
}
