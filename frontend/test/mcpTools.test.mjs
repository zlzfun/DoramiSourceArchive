// 设置 → MCP 接入 / Agent 技能包的清单对账守卫（issue #362 Wave 3）。
// 直接解析 src/mcp_server.py、src/services/token_usage.py 与 src/api/skill_router.py 源码，锁住四件事：
//   1. 13 个 MCP 工具与 4 个 MCP Prompt 同后端 MCP_TOOLS_MANIFEST / MCP_PROMPTS_MANIFEST 及
//      build_mcp_app 里的 @mcp.tool / @mcp.prompt 注册一一对应，一条不多一条不少；
//   2. 每个工具与 Prompt 的必填参数、可选参数及顺序与 Python 函数签名完全一致；
//   3. 每个工具的鉴权解析器（dfeed_ 专属 vs dfeed_/dsub_ 订阅域 vs 可选令牌）与交付计量（mcp:<name> → GROUP_MCP）一一对上；
//   4. 桌面/编码 Agent 配置生成（Claude CLI / Claude & Cursor JSON / Codex TOML / OpenCode JSON / URL）、
//      同次设置会话明文令牌自动带入、Shell 单引号转义与公开技能包端点全部自洽，且读者面文案零架构词泄漏。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

import {
  MCP_CLIENT_FORMATS,
  MCP_PROMPTS,
  MCP_TOKEN_PLACEHOLDER,
  MCP_TOOLS,
  MCP_TOOL_GROUPS,
  PUBLIC_SKILL_PATH,
  SKILL_TARGETS,
  buildMcpClientConfig,
  buildSkillDownloadUrl,
  buildSkillInstallCommand,
  formatMcpParams,
  mcpToolScopeLabel,
  shellSingleQuote,
} from '../src/utils/mcpTools.js';
import { DELIVERY_GROUPS, channelLabel } from '../src/utils/deliveryChannels.js';
import { pyCode } from './feedEndpoints.test.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, '../..');
const read = (rel) => readFileSync(path.join(repo, rel), 'utf8');

const UPDATE = '请同步更新 frontend/src/utils/mcpTools.js（或 frontend/test/mcpTools.test.mjs 的解析器）';

function parenBody(text, open, where) {
  let depth = 0;
  let quote = null;
  for (let i = open; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === '\\') i += 1;
      else if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") quote = ch;
    else if (ch === '(' || ch === '[' || ch === '{') depth += 1;
    else if (ch === ')' || ch === ']' || ch === '}') {
      depth -= 1;
      if (depth === 0) return { content: text.slice(open + 1, i), close: i };
    }
  }
  throw new Error(`${where}: 括号未闭合。${UPDATE}`);
}

function topLevelIndexes(body, sep) {
  const found = [];
  let depth = 0;
  let quote = null;
  for (let i = 0; i < body.length; i += 1) {
    const ch = body[i];
    if (quote) {
      if (ch === '\\') i += 1;
      else if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") quote = ch;
    else if (ch === '(' || ch === '[' || ch === '{') depth += 1;
    else if (ch === ')' || ch === ']' || ch === '}') depth -= 1;
    else if (ch === sep && depth === 0) found.push(i);
  }
  return found;
}

function splitTopLevel(body) {
  const cuts = [-1, ...topLevelIndexes(body, ','), body.length];
  return cuts
    .slice(1)
    .map((end, n) => body.slice(cuts[n] + 1, end).trim())
    .filter(Boolean);
}

function parseManifestNames(code, varName) {
  const decl = new RegExp(`^${varName}(?:\\s*:[^=]+)?\\s*=\\s*\\[`, 'm').exec(code);
  assert.ok(decl, `mcp_server.py: 未找到 ${varName}。${UPDATE}`);
  const openIdx = decl.index + decl[0].length - 1;
  const { content } = parenBody(code, openIdx, varName);
  return splitTopLevel(content).map((entry) => {
    const m = /"name"\s*:\s*"([^"]+)"/.exec(entry);
    assert.ok(m, `${varName}: 条目未读到 "name": ${entry.slice(0, 60)}。${UPDATE}`);
    return m[1];
  });
}

function parseSignatureParams(rawSig, where) {
  const requiredParams = [];
  const optionalParams = [];
  for (const piece of splitTopLevel(rawSig)) {
    if (piece === '*' || piece === '/') continue;
    const name = /^\*{0,2}(\w+)\s*(?:[:=]|$)/.exec(piece)?.[1];
    assert.ok(name, `${where}: 无法解析参数段「${piece}」。${UPDATE}`);
    const eq = topLevelIndexes(piece, '=')[0];
    if (eq === undefined) requiredParams.push(name);
    else optionalParams.push(name);
  }
  return { requiredParams, optionalParams };
}

export function parseBackendMcp(rawPython) {
  const code = pyCode(rawPython);
  const manifestTools = parseManifestNames(code, 'MCP_TOOLS_MANIFEST');
  const manifestPrompts = parseManifestNames(code, 'MCP_PROMPTS_MANIFEST');

  const factoryIdx = code.search(/^def build_mcp_app\(/m);
  assert.ok(factoryIdx !== -1, `mcp_server.py: 未找到 build_mcp_app。${UPDATE}`);
  const factoryCode = code.slice(factoryIdx);

  const tools = [];
  const prompts = [];
  const decRe = /^ {4}@mcp\.(tool|prompt)\(/gm;
  let m;
  while ((m = decRe.exec(factoryCode))) {
    const kind = m[1];
    const openParen = m.index + m[0].length - 1;
    const decArgs = parenBody(factoryCode, openParen, `@mcp.${kind}`);
    const afterDec = factoryCode.slice(decArgs.close + 1);
    const defMatch = /^\s*(async\s+)?def\s+(\w+)\(/.exec(afterDec);
    assert.ok(defMatch, `@mcp.${kind} 后未紧跟函数定义。${UPDATE}`);
    const isAsync = Boolean(defMatch[1]);
    const fnName = defMatch[2];
    const sigOpen = decArgs.close + 1 + defMatch[0].length - 1;
    const sig = parenBody(factoryCode, sigOpen, fnName);
    const { requiredParams, optionalParams } = parseSignatureParams(sig.content, fnName);

    // 截取本注册函数体（到下一个 4 空格缩进的 @mcp. 或 return mcp 为止）
    const restAfterSig = factoryCode.slice(sig.close + 1);
    const bodyEnd = restAfterSig.search(/\n {4}(?:@mcp\.|return mcp\b)/);
    const fnBody = restAfterSig.slice(0, bodyEnd === -1 ? undefined : bodyEnd);

    if (kind === 'tool') {
      const explicitName = /\bname\s*=\s*"([^"]+)"/.exec(decArgs.content)?.[1] || fnName;
      let auth = 'unknown';
      if (fnBody.includes('_resolve_feed_identity(')) auth = 'feed_token';
      else if (fnBody.includes('_resolve_subscription_scope(')) auth = 'subscription_token';
      else if (fnBody.includes('_resolve_actual_subscriptions(')) auth = 'optional_token';

      const meteredNames = [...fnBody.matchAll(/_record_usage\([^,]+,\s*[^,]+,\s*"([^"]+)"/g)].map((hit) => hit[1]);
      tools.push({
        name: explicitName,
        isAsync,
        hasReadOnlyAnnotations: decArgs.content.includes('annotations=_READONLY_ANNOTATIONS'),
        requiredParams,
        optionalParams,
        auth,
        meteredNames: [...new Set(meteredNames)],
      });
    } else {
      const promptName = /\bname\s*=\s*"([^"]+)"/.exec(decArgs.content)?.[1] || fnName;
      prompts.push({
        name: promptName,
        requiredParams,
        optionalParams,
      });
    }
  }

  return { manifestTools, manifestPrompts, tools, prompts };
}

const backend = parseBackendMcp(read('src/mcp_server.py'));

test('解析器反向自检：增删工具、改参数名或必填属性均能被立即捕获', () => {
  const sample = [
    'MCP_TOOLS_MANIFEST: list[dict[str, str]] = [{"name": "alpha", "description": "d"}]',
    'MCP_PROMPTS_MANIFEST: list[dict[str, str]] = [{"name": "p1", "description": "d"}]',
    'def build_mcp_app(db_sink):',
    '    @mcp.tool(annotations=_READONLY_ANNOTATIONS)',
    '    async def alpha(x: int, y: Optional[str] = None) -> dict:',
    '        """doc with @mcp.tool( fake )"""',
    '        ok, tok, ident = _resolve_feed_identity(y)',
    '        _record_usage(tok, ident, "alpha", 1, True)',
    '        return {}',
    '    @mcp.prompt(name="p1")',
    '    def p1(topic: str, days: int = 7) -> str:',
    '        return topic',
    '    return mcp',
  ].join('\n');
  const parsed = parseBackendMcp(sample);
  assert.deepEqual(parsed.manifestTools, ['alpha']);
  assert.deepEqual(parsed.tools[0].requiredParams, ['x']);
  assert.deepEqual(parsed.tools[0].optionalParams, ['y']);
  assert.equal(parsed.tools[0].auth, 'feed_token');
  assert.deepEqual(parsed.prompts[0].requiredParams, ['topic']);
  assert.deepEqual(parsed.prompts[0].optionalParams, ['days']);

  // 反向突变：若参数从必填改为可选，requiredParams 立即变化，与原契约不等
  const mutated = parseBackendMcp(sample.replace('x: int', 'x: int = 1'));
  assert.notDeepEqual(mutated.tools[0].requiredParams, parsed.tools[0].requiredParams);
});

test('13 个 MCP 工具与 4 个 MCP Prompt 同后端 Manifest 及装饰器注册完全一致', () => {
  assert.equal(MCP_TOOLS.length, 13);
  assert.equal(MCP_PROMPTS.length, 4);

  const frontendToolNames = MCP_TOOLS.map((t) => t.name).sort();
  assert.deepEqual(frontendToolNames, [...backend.manifestTools].sort(), '前端 MCP_TOOLS 与后端 MCP_TOOLS_MANIFEST 不一致');
  assert.deepEqual(frontendToolNames, backend.tools.map((t) => t.name).sort(), '前端 MCP_TOOLS 与后端 @mcp.tool 注册不一致');
  assert.equal(new Set(MCP_TOOLS.map((t) => t.name)).size, MCP_TOOLS.length, '前端 MCP_TOOLS 存在重复工具名');

  const frontendPromptNames = MCP_PROMPTS.map((p) => p.name).sort();
  assert.deepEqual(frontendPromptNames, [...backend.manifestPrompts].sort(), '前端 MCP_PROMPTS 与后端 MCP_PROMPTS_MANIFEST 不一致');
  assert.deepEqual(frontendPromptNames, backend.prompts.map((p) => p.name).sort(), '前端 MCP_PROMPTS 与后端 @mcp.prompt 注册不一致');
});

test('每个工具与 Prompt 的必填/可选参数、只读注解、鉴权作用域与交付计量通道逐项对齐', () => {
  const byBackendTool = new Map(backend.tools.map((t) => [t.name, t]));
  for (const tool of MCP_TOOLS) {
    const bt = byBackendTool.get(tool.name);
    assert.ok(bt, `${tool.name} 在后端未注册`);
    assert.ok(bt.isAsync, `${tool.name} 必须为 async def（线程池非阻塞）`);
    assert.ok(bt.hasReadOnlyAnnotations, `${tool.name} 必须声明 annotations=_READONLY_ANNOTATIONS`);
    assert.deepEqual(tool.requiredParams, bt.requiredParams, `${tool.name} 的必填参数与后端签名不一致`);
    assert.deepEqual(tool.optionalParams, bt.optionalParams, `${tool.name} 的可选参数（或顺序）与后端签名不一致`);
    assert.equal(tool.auth, bt.auth, `${tool.name} 的鉴权级别（${tool.auth}）与后端（${bt.auth}）不一致`);

    if (tool.auth === 'optional_token') {
      assert.equal(tool.channel, null);
      assert.deepEqual(bt.meteredNames, []);
    } else {
      assert.deepEqual(bt.meteredNames, [tool.name], `${tool.name} 的 _record_usage 计量名必须与工具名一致`);
      assert.equal(tool.channel, `mcp:${tool.name}`);
      assert.equal(channelLabel(tool.channel), `mcp · ${tool.name}`);
    }
  }

  // 分组边界与鉴权级别自洽：订阅组必须走 subscription_token，个人组走 feed_token
  for (const group of MCP_TOOL_GROUPS) {
    for (const tool of group.tools) {
      if (group.key === 'personal') assert.equal(tool.auth, 'feed_token', `${tool.name} 属于个人偏好与早报组，必须仅认 dfeed_`);
      if (group.key === 'subscribed') assert.equal(tool.auth, 'subscription_token', `${tool.name} 属于订阅组，必须走订阅域解析`);
    }
  }

  // token_usage.py 中 mcp: 前缀归入 GROUP_MCP，且前端 DELIVERY_GROUPS 有对应 mcp 组
  const usagePy = pyCode(read('src/services/token_usage.py'));
  assert.ok(/MCP_PREFIX\s*=\s*"mcp:"/.test(usagePy), 'token_usage.py 必须维持 MCP_PREFIX = "mcp:"');
  assert.ok(usagePy.includes('startswith(MCP_PREFIX)'), 'token_usage.channel_group 必须将 mcp: 前缀归入 GROUP_MCP');
  assert.equal(DELIVERY_GROUPS.find((g) => g.key === 'mcp')?.name, 'MCP');

  const byBackendPrompt = new Map(backend.prompts.map((p) => [p.name, p]));
  for (const prompt of MCP_PROMPTS) {
    const bp = byBackendPrompt.get(prompt.name);
    assert.ok(bp, `Prompt ${prompt.name} 在后端未注册`);
    assert.deepEqual(prompt.requiredParams, bp.requiredParams, `Prompt ${prompt.name} 的必填参数不一致`);
    assert.deepEqual(prompt.optionalParams, bp.optionalParams, `Prompt ${prompt.name} 的可选参数不一致`);
  }
});

test('桌面/编码 Agent 配置生成、同次会话明文令牌带入与 Shell 安全转义', () => {
  const url = 'https://reader.example:8443/mcp';

  // 1) 未带会话明文令牌时使用统一占位符
  const cliDefault = buildMcpClientConfig('cli', url);
  assert.equal(
    cliDefault,
    `claude mcp add --transport http dorami-archive 'https://reader.example:8443/mcp' --header 'Authorization: Bearer ${MCP_TOKEN_PLACEHOLDER}'`,
  );

  const jsonDefault = JSON.parse(buildMcpClientConfig('claude', url));
  assert.deepEqual(jsonDefault, {
    mcpServers: {
      'dorami-archive': {
        type: 'http',
        url,
        headers: { Authorization: `Bearer ${MCP_TOKEN_PLACEHOLDER}` },
      },
    },
  });

  // 2) 同次设置会话内刚签发明文 dfeed_ 令牌时，四种配置全部自动带入真实令牌
  const liveTok = 'dfeed_LiveSessionToken_99';
  assert.ok(buildMcpClientConfig('cli', url, liveTok).includes(`Bearer ${liveTok}`));
  assert.equal(
    JSON.parse(buildMcpClientConfig('claude', url, liveTok)).mcpServers['dorami-archive'].headers.Authorization,
    `Bearer ${liveTok}`,
  );
  assert.equal(
    JSON.parse(buildMcpClientConfig('opencode', url, liveTok)).mcp['dorami-archive'].headers.Authorization,
    `Bearer ${liveTok}`,
  );
  const codexLive = buildMcpClientConfig('codex', url, liveTok);
  assert.ok(codexLive.includes(`url = "${url}"`));
  assert.ok(codexLive.includes(`export DORAMI_TOKEN=${liveTok}`));
  assert.equal(buildMcpClientConfig('url', url, liveTok), url);

  // 3) Shell 单引号安全转义（含单引号或 $(...) 字符也不会逃逸单引号上下文）
  assert.equal(shellSingleQuote("a'b$(id)"), "'a'\\''b$(id)'");

  // 4) 参数格式化与范围签
  assert.equal(formatMcpParams({ requiredParams: ['event_id'], optionalParams: ['window_hours'] }), 'event_id, window_hours?');
  assert.equal(formatMcpParams({ requiredParams: [], optionalParams: [] }), '（无参数）');
  const [personalGroup, globalGroup, subGroup] = MCP_TOOL_GROUPS;
  assert.equal(mcpToolScopeLabel(personalGroup, false), '个人账户与公开内容');
  assert.equal(mcpToolScopeLabel(globalGroup, false), '全站公开内容');
  assert.equal(mcpToolScopeLabel(subGroup, false), '已订阅来源');
  assert.equal(mcpToolScopeLabel(subGroup, true), '全站公开内容');
  assert.equal(MCP_CLIENT_FORMATS.length, 5);
});

test('公开技能包端点与桌面/编码 Agent 安装命令对账，且设置组件与读者文案零漂移', () => {
  const skillPy = pyCode(read('src/api/skill_router.py'));
  assert.ok(
    skillPy.includes(`"${PUBLIC_SKILL_PATH}"`),
    `skill_router.py 未声明公开技能下载路由 ${PUBLIC_SKILL_PATH}`,
  );
  assert.equal(buildSkillDownloadUrl('https://reader.example/'), 'https://reader.example/api/public/skill/daily-brief');
  for (const target of SKILL_TARGETS) {
    assert.ok(target.dir.startsWith('~/') && target.dir.endsWith('/skills/'), `${target.key} 目录格式异常: ${target.dir}`);
    const cmd = buildSkillInstallCommand('https://reader.example', target.key);
    assert.ok(cmd.includes("'https://reader.example/api/public/skill/daily-brief'"));
    assert.ok(cmd.includes(`mkdir -p ${target.dir}`) && cmd.includes(`-d ${target.dir}`));
  }

  // 组件必须从 utils/mcpTools.js 渲染，不再内联手写工具清单或旧私有下载地址
  const mcpSection = read('frontend/src/components/settings/McpAccessSection.jsx');
  const skillSection = read('frontend/src/components/settings/SkillSection.jsx');
  assert.ok(mcpSection.includes("from '../../utils/mcpTools'"));
  assert.ok(mcpSection.includes('MCP_TOOL_GROUPS.map(') && mcpSection.includes('MCP_PROMPTS.map('));
  assert.ok(!/const TOOLS\s*=/.test(mcpSection), 'McpAccessSection.jsx 不应再手写静态 TOOLS 数组');
  assert.ok(skillSection.includes('PUBLIC_SKILL_PATH') && !skillSection.includes("'/api/skill/daily-brief'"));

  // 读者面文案纪律（AGENTS.md 硬规则 2）：不漏内部架构词（归档/采集/分发/层），统一叫「兴趣」不叫「关注」
  const forbiddenReaderWords = /归档|采集|分发|层|关注/;
  for (const group of MCP_TOOL_GROUPS) {
    assert.ok(!forbiddenReaderWords.test(group.label), `工具组名含禁用词: ${group.label}`);
    for (const tool of group.tools) {
      assert.ok(!forbiddenReaderWords.test(tool.desc), `${tool.name} 描述含禁用词: ${tool.desc}`);
    }
  }
  for (const prompt of MCP_PROMPTS) {
    assert.ok(!forbiddenReaderWords.test(prompt.desc), `${prompt.name} 描述含禁用词: ${prompt.desc}`);
  }
});
