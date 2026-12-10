// 设置 → MCP 接入 / Agent 技能包的清单与安全状态机对账守卫（issue #362 Wave 3）。
// 直接解析 src/mcp_server.py、src/services/token_usage.py、src/api/skill_router.py 与 src/api/app.py 源码，锁住六件事：
//   1. 13 个 MCP 工具与 4 个 MCP Prompt 同后端 Manifest 及装饰器注册一一对应；
//   2. 每个工具与 Prompt 的必填/可选参数及顺序、_READONLY_ANNOTATIONS 四项只读布尔真值与后端完全一致；
//   3. 每个工具唯一调用对应的鉴权解析器，且成功（True）与拒绝（False）两条计量路径均上报 mcp:<tool_name> → GROUP_MCP("mcp")；
//   4. 公开技能包路由必须为匿名可达的 HTTP GET，按钮与 mktemp 安装命令共用 API_BASE_URL 解析（兼容同源与跨源部署）；
//   5. 设置弹窗明文令牌状态机防迟到回写、防换号串号、跨页保持显示/隐藏态、状态读取失败禁无确认轮换、他处轮换自动失效；
//   6. 项目级 .mcp.json 恒用 ${DORAMI_TOKEN} 防入库泄密，Codex 主框纯 TOML 不落明文注释，读者面组件与折叠说明零架构禁词。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import React from 'react';
import { createRoot } from 'react-dom/client';
import { transformWithOxc } from 'vite';

import {
  MCP_CLIENT_FORMATS,
  MCP_PROMPTS,
  MCP_TOKEN_PLACEHOLDER,
  MCP_TOOLS,
  MCP_TOOL_GROUPS,
  PUBLIC_SKILL_PATH,
  SKILL_TARGETS,
  applyIssuedSessionToken,
  beginSessionTokenRotation,
  buildExportTokenCommand,
  buildMcpClientBundle,
  buildMcpClientConfig,
  buildSkillDownloadUrl,
  buildSkillInstallCommand,
  createEmptySessionTokenState,
  finishSessionTokenRotation,
  formatMcpParams,
  isConfirmedMcpEndpoint,
  mcpToolScopeLabel,
  projectVisibleSessionToken,
  reconcileSessionTokenWithServer,
  resetSessionTokenState,
  resolveApiRoot,
  resolveMcpEndpointUrl,
  sanitizeMcpUrl,
  setSessionTokenRevealed,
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

function parseKeywordDict(body) {
  const out = {};
  for (const piece of splitTopLevel(body)) {
    const eq = topLevelIndexes(piece, '=')[0];
    if (eq === undefined) continue;
    const key = piece.slice(0, eq).trim();
    const val = piece.slice(eq + 1).trim();
    if (/^\w+$/.test(key)) out[key] = val;
  }
  return out;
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

  // 解析 _READONLY_ANNOTATIONS = ToolAnnotations(...) 的真实关键字参数真值
  const annDecl = /^_READONLY_ANNOTATIONS\s*=\s*ToolAnnotations\(/m.exec(code);
  assert.ok(annDecl, `mcp_server.py: 未找到 _READONLY_ANNOTATIONS 定义。${UPDATE}`);
  const annArgs = parseKeywordDict(
    parenBody(code, annDecl.index + annDecl[0].length - 1, '_READONLY_ANNOTATIONS').content,
  );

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

    const restAfterSig = factoryCode.slice(sig.close + 1);
    const bodyEnd = restAfterSig.search(/\n {4}(?:@mcp\.|return mcp\b)/);
    const fnBody = restAfterSig.slice(0, bodyEnd === -1 ? undefined : bodyEnd);

    if (kind === 'tool') {
      const explicitName = /\bname\s*=\s*"([^"]+)"/.exec(decArgs.content)?.[1] || fnName;
      const resolvers = [];
      if (fnBody.includes('_resolve_feed_identity(')) resolvers.push('feed_token');
      if (fnBody.includes('_resolve_subscription_scope(')) resolvers.push('subscription_token');
      if (fnBody.includes('_resolve_actual_subscriptions(')) resolvers.push('optional_token');

      const usageCalls = [];
      for (const hit of fnBody.matchAll(/_record_usage\(/g)) {
        const callArgs = splitTopLevel(
          parenBody(fnBody, hit.index + hit[0].length - 1, `${explicitName}._record_usage`).content,
        );
        assert.equal(callArgs.length, 5, `${explicitName}: _record_usage 实参数量异常`);
        const toolLit = /^"([^"]+)"$/.exec(callArgs[2])?.[1] || null;
        const okLit = callArgs[4];
        usageCalls.push({ toolName: toolLit, okExpr: okLit });
      }

      const usesSharedReadonly =
        parseKeywordDict(decArgs.content).annotations === '_READONLY_ANNOTATIONS' &&
        annArgs.readOnlyHint === 'True' &&
        annArgs.destructiveHint === 'False' &&
        annArgs.idempotentHint === 'True' &&
        annArgs.openWorldHint === 'False';

      tools.push({
        name: explicitName,
        isAsync,
        isStrictlyReadOnly: usesSharedReadonly,
        requiredParams,
        optionalParams,
        resolvers,
        auth: resolvers.length === 1 ? resolvers[0] : `ambiguous(${resolvers.join(',')})`,
        usageCalls,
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

  return { manifestTools, manifestPrompts, annArgs, tools, prompts };
}

export function parseTokenUsageMcpGroup(rawUsagePython) {
  const code = pyCode(rawUsagePython);
  const consts = new Map(
    [...code.matchAll(/^([A-Z_]+)\s*=\s*"([^"]+)"\s*$/gm)].map((m) => [m[1], m[2]]),
  );
  const prefix = consts.get('MCP_PREFIX');
  const cgStart = code.search(/^def channel_group\(/m);
  assert.ok(cgStart !== -1, `token_usage.py: 未找到 channel_group。${UPDATE}`);
  const cgRest = code.slice(cgStart + 1);
  const cgEnd = cgRest.search(/\n(?:def |class |@)/);
  const cgBody = cgRest.slice(0, cgEnd === -1 ? undefined : cgEnd);
  const branch = /if\s+\w+\.startswith\(MCP_PREFIX\):\s*\n\s*return\s+(\w+)/.exec(cgBody);
  assert.ok(branch, `token_usage.channel_group: 未找到 startswith(MCP_PREFIX) 分支。${UPDATE}`);
  const groupConst = branch[1];
  const groupValue = consts.get(groupConst) ?? null;
  return { prefix, groupConst, groupValue };
}

export function parsePublicSkillRoute(rawSkillPython) {
  const code = pyCode(rawSkillPython);
  const routes = [];
  for (const m of code.matchAll(/^@router\.(get|post|put|delete|patch|api_route)\(\s*"([^"]+)"/gm)) {
    routes.push({ method: m[1].toUpperCase(), path: m[2] });
  }
  return routes;
}

const rawMcpPy = read('src/mcp_server.py');
const rawUsagePy = read('src/services/token_usage.py');
const rawSkillPy = read('src/api/skill_router.py');
const backend = parseBackendMcp(rawMcpPy);

test('解析器反向突变自检：readOnlyHint 改假、mcp 归组改文章、公开技能下载改 POST、改参数必填均立即失败', () => {
  // 1) readOnlyHint=True -> False 必须使 isStrictlyReadOnly 变 false
  const mutatedReadOnly = parseBackendMcp(rawMcpPy.replace('readOnlyHint=True', 'readOnlyHint=False'));
  assert.equal(mutatedReadOnly.tools[0].isStrictlyReadOnly, false);

  // 2) channel_group 把 MCP_PREFIX 归入 GROUP_ARTICLES 必须被检出不等于 'mcp'
  const mutatedGroup = parseTokenUsageMcpGroup(
    rawUsagePy.replace('return GROUP_MCP', 'return GROUP_ARTICLES'),
  );
  assert.equal(mutatedGroup.groupValue, 'articles');
  assert.notEqual(mutatedGroup.groupValue, 'mcp');

  // 3) 公开技能下载从 @router.get 改为 @router.post 必须使 GET 匹配消失
  const mutatedSkill = parsePublicSkillRoute(
    rawSkillPy.replace(`@router.get("${PUBLIC_SKILL_PATH}")`, `@router.post("${PUBLIC_SKILL_PATH}")`),
  );
  assert.ok(!mutatedSkill.some((r) => r.method === 'GET' && r.path === PUBLIC_SKILL_PATH));

  // 4) 参数从必填改为可选立即改变 requiredParams
  const mutatedParam = parseBackendMcp(
    rawMcpPy.replace('async def get_article(article_id: str,', 'async def get_article(article_id: str = "",'),
  );
  const ga = mutatedParam.tools.find((t) => t.name === 'get_article');
  assert.deepEqual(ga.requiredParams, []);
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

test('每个工具与 Prompt 的参数签名、只读注解真值、唯一鉴权解析器与成功/拒绝双路径计量逐项对齐', () => {
  const byBackendTool = new Map(backend.tools.map((t) => [t.name, t]));
  for (const tool of MCP_TOOLS) {
    const bt = byBackendTool.get(tool.name);
    assert.ok(bt, `${tool.name} 在后端未注册`);
    assert.ok(bt.isAsync, `${tool.name} 必须为 async def（线程池非阻塞）`);
    assert.ok(bt.isStrictlyReadOnly, `${tool.name} 必须绑定 readOnlyHint=True 且 destructiveHint=False 的只读注解`);
    assert.deepEqual(tool.requiredParams, bt.requiredParams, `${tool.name} 的必填参数与后端签名不一致`);
    assert.deepEqual(tool.optionalParams, bt.optionalParams, `${tool.name} 的可选参数（或顺序）与后端签名不一致`);
    assert.equal(bt.resolvers.length, 1, `${tool.name} 必须且只能调用一种鉴权解析器，实际: ${bt.resolvers}`);
    assert.equal(tool.auth, bt.auth, `${tool.name} 的鉴权级别（${tool.auth}）与后端（${bt.auth}）不一致`);

    if (tool.auth === 'optional_token') {
      assert.equal(tool.channel, null);
      assert.deepEqual(bt.usageCalls, []);
    } else {
      assert.ok(bt.usageCalls.length >= 2, `${tool.name} 必须同时具备鉴权失败(False)与调用成功(True)计量`);
      for (const call of bt.usageCalls) {
        assert.equal(call.toolName, tool.name, `${tool.name} 的 _record_usage 工具名不匹配: ${call.toolName}`);
      }
      assert.ok(bt.usageCalls.some((c) => c.okExpr === 'False'), `${tool.name} 缺少 rejected(ok=False) 计量`);
      assert.ok(bt.usageCalls.some((c) => c.okExpr === 'True'), `${tool.name} 缺少成功(ok=True) 计量`);
      assert.equal(tool.channel, `mcp:${tool.name}`);
      assert.equal(channelLabel(tool.channel), `mcp · ${tool.name}`);
    }
  }

  for (const group of MCP_TOOL_GROUPS) {
    for (const tool of group.tools) {
      if (group.key === 'personal') assert.equal(tool.auth, 'feed_token', `${tool.name} 属于个人偏好与早报组，必须仅认 dfeed_`);
      if (group.key === 'subscribed') assert.equal(tool.auth, 'subscription_token', `${tool.name} 属于订阅组，必须走订阅域解析`);
    }
  }

  const usageInfo = parseTokenUsageMcpGroup(rawUsagePy);
  assert.equal(usageInfo.prefix, 'mcp:');
  assert.equal(usageInfo.groupConst, 'GROUP_MCP');
  assert.equal(usageInfo.groupValue, 'mcp', 'mcp: 前缀在 token_usage.channel_group 中必须归入 mcp 组');
  assert.equal(DELIVERY_GROUPS.find((g) => g.key === usageInfo.groupValue)?.name, 'MCP');

  const byBackendPrompt = new Map(backend.prompts.map((p) => [p.name, p]));
  for (const prompt of MCP_PROMPTS) {
    const bp = byBackendPrompt.get(prompt.name);
    assert.ok(bp, `Prompt ${prompt.name} 在后端未注册`);
    assert.deepEqual(prompt.requiredParams, bp.requiredParams, `Prompt ${prompt.name} 的必填参数不一致`);
    assert.deepEqual(prompt.optionalParams, bp.optionalParams, `Prompt ${prompt.name} 的可选参数不一致`);
  }
});

test('设置柜明文令牌会话状态机：迟到响应拦截、换号隔离、隐藏态跨页保持与服务端轮换对账', () => {
  // 1) 打开弹窗（alice, epoch=1），发起签发后在响应返回前关闭弹窗（epoch=2），迟到响应不得回写，重开后（epoch=3）仍为空
  let st = createEmptySessionTokenState(0, 'alice');
  st = resetSessionTokenState(st, 'alice');
  assert.equal(st.epoch, 1);
  const inFlightEpoch = st.epoch;

  // 关闭弹窗
  st = resetSessionTokenState(st, 'alice');
  assert.equal(st.epoch, 2);
  assert.equal(st.token, '');

  // 迟到响应到达（弹窗已关 isOpen=false，且 epoch=1 !== 2）
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_late_leak', tokenPreview: 'dfeed_...leak', epoch: inFlightEpoch, username: 'alice' },
    { isOpen: false, currentUsername: 'alice' },
  );
  assert.equal(st.token, '');

  // 即便此时用户已重新打开弹窗（isOpen=true, epoch=3），旧 epoch=1 的迟到响应依然被拦截
  st = resetSessionTokenState(st, 'alice');
  assert.equal(st.epoch, 3);
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_late_leak', tokenPreview: 'dfeed_...leak', epoch: inFlightEpoch, username: 'alice' },
    { isOpen: true, currentUsername: 'alice' },
  );
  assert.equal(st.token, '');

  // 2) 弹窗打开期间从 alice 切换到 bob：alice 的在途响应不得写入 bob 会话
  const aliceEpoch = st.epoch;
  st = resetSessionTokenState(st, 'bob');
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_alice_tok', tokenPreview: 'dfeed_...alic', epoch: aliceEpoch, username: 'alice' },
    { isOpen: true, currentUsername: 'bob' },
  );
  assert.equal(st.token, '');

  // 3) 正常当期签发成功（必须先 beginSessionTokenRotation 分配 rotateId）：默认 revealed=true；点隐藏后跨页保持 revealed=false
  const bobEpoch = st.epoch;
  st = beginSessionTokenRotation(st, { rotateId: 1, isOpen: true, currentUsername: 'bob' });
  assert.equal(st.rotating, true);
  // 缺省 rotateId 的调用必须保持原值与原 rotating 状态不变（F5 R5）
  const beforeMissingId = st;
  st = finishSessionTokenRotation(st, { epoch: bobEpoch, username: 'bob' });
  assert.equal(st.rotating, true);
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_missing_id', tokenPreview: 'dfeed_...miss', epoch: bobEpoch, username: 'bob' },
    { isOpen: true, currentUsername: 'bob' },
  );
  assert.equal(st, beforeMissingId);
  assert.equal(st.token, '');
  assert.equal(st.rotating, true);

  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_bob_live_1', tokenPreview: 'dfeed_...bob1', epoch: bobEpoch, rotateId: 1, username: 'bob' },
    { isOpen: true, currentUsername: 'bob' },
  );
  assert.equal(st.token, 'dfeed_bob_live_1');
  assert.equal(st.revealed, true);
  assert.equal(st.rotating, false);

  st = setSessionTokenRevealed(st, false);
  assert.equal(st.revealed, false);
  // 同预览对账保持不变且保持隐藏态
  const bobIssueSeq1 = st.issueSeq;
  st = reconcileSessionTokenWithServer(
    st,
    { exists: true, token_preview: 'dfeed_...bob1' },
    { reqEpoch: bobEpoch, reqIssueSeq: bobIssueSeq1, currentUsername: 'bob' },
  );
  assert.equal(st.token, 'dfeed_bob_live_1');
  assert.equal(st.revealed, false);

  // 4) 连续两次轮换（F5）：第一次轮换的状态 GET 迟于第二次轮换返回时，旧 issueSeq 的预览不得清掉第二次刚签发的有效明文
  st = beginSessionTokenRotation(st, { rotateId: 2, isOpen: true, currentUsername: 'bob' });
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_bob_live_2', tokenPreview: 'dfeed_...bob2', epoch: bobEpoch, rotateId: 2, username: 'bob' },
    { isOpen: true, currentUsername: 'bob' },
  );
  assert.equal(st.token, 'dfeed_bob_live_2');
  assert.notEqual(st.issueSeq, bobIssueSeq1);
  // 接受编号 2 的新令牌后，再传入缺少 rotateId 的旧结果或旧 rotateId=1 的结果 -> 均不得覆盖编号 2 的有效令牌！
  st = applyIssuedSessionToken(
    st,
    { token: 'dfeed_bob_no_id_old', tokenPreview: 'dfeed_...old0', epoch: bobEpoch, username: 'bob' },
    { isOpen: true, currentUsername: 'bob' },
  );
  assert.equal(st.token, 'dfeed_bob_live_2');
  // 第一次轮换的状态 GET 迟到（带旧 reqIssueSeq = bobIssueSeq1 与旧预览 dfeed_...bob1）-> 必须忽略！
  st = reconcileSessionTokenWithServer(
    st,
    { exists: true, token_preview: 'dfeed_...bob1' },
    { reqEpoch: bobEpoch, reqIssueSeq: bobIssueSeq1, currentUsername: 'bob' },
  );
  assert.equal(st.token, 'dfeed_bob_live_2');
  assert.equal(st.tokenPreview, 'dfeed_...bob2');

  // 5) 另一标签页轮换导致当期状态 GET（匹配当前 epoch + issueSeq）返回新 token_preview -> 自动清除缓存旧明文
  st = reconcileSessionTokenWithServer(
    st,
    { exists: true, token_preview: 'dfeed_...bob3' },
    { reqEpoch: bobEpoch, reqIssueSeq: st.issueSeq, currentUsername: 'bob' },
  );
  assert.equal(st.token, '');
  assert.equal(st.tokenPreview, '');
  assert.equal(st.revealed, false);
});

test('SettingsModal 组件级提交序列（F1）：同一打开弹窗从 Alice 切换到 Bob 或关闭时，首帧 React 提交即零明文串号', async () => {
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const prevAct = globalThis.IS_REACT_ACT_ENVIRONMENT;
  const restoreGlobal = (key, val) => {
    if (val === undefined) delete globalThis[key];
    else globalThis[key] = val;
  };

  try {
    const docStub = { nodeType: 9, addEventListener() {}, removeEventListener() {}, activeElement: null };
    const container = {
      nodeType: 1,
      nodeName: 'DIV',
      tagName: 'DIV',
      namespaceURI: 'http://www.w3.org/1999/xhtml',
      ownerDocument: docStub,
      addEventListener() {},
      removeEventListener() {},
    };
    docStub.documentElement = container;
    globalThis.window = { document: docStub, HTMLIFrameElement: class {} };
    docStub.defaultView = globalThis.window;
    globalThis.document = docStub;
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;

    const modalSrc = read('frontend/src/components/SettingsModal.jsx');
    const { code } = await transformWithOxc(
      modalSrc.replace(/^import[\s\S]*?;\n/gm, '').replace('export default function SettingsModal', 'function SettingsModal'),
      'SettingsModal.jsx',
      { jsx: { runtime: 'classic' } },
    );

    let latestProps = null;
    const commits = [];
    function FeedTokenSection(props) {
      React.useLayoutEffect(() => {
        latestProps = props;
        commits.push({
          user: props.username,
          stateOwner: props.sessionToken.username,
          hasToken: Boolean(props.sessionToken.token),
          token: props.sessionToken.token,
          epoch: props.sessionToken.epoch,
        });
      });
      return null;
    }
    function findChild(node, targetType) {
      if (Array.isArray(node)) return node.map((c) => findChild(c, targetType)).find(Boolean) ?? null;
      if (!React.isValidElement(node)) return null;
      return node.type === targetType ? node : findChild(node.props?.children, targetType);
    }
    const Empty = () => null;
    const deps = {
      React,
      useCallback: React.useCallback,
      useEffect: React.useEffect,
      useMemo: React.useMemo,
      useRef: React.useRef,
      useState: React.useState,
      Modal: ({ open, children }) => (open ? (findChild(children, FeedTokenSection) ?? null) : null),
      markFeedbackSeen: () => {},
      rotateFeedToken: async () => ({ token: 'dfeed_alice_secret', token_preview: 'dfeed_...alic' }),
      runAction: async (fn, { onSuccess } = {}) => {
        const res = await fn();
        onSuccess?.(res);
        return res;
      },
      applyIssuedSessionToken,
      beginSessionTokenRotation,
      createEmptySessionTokenState,
      finishSessionTokenRotation,
      projectVisibleSessionToken,
      reconcileSessionTokenWithServer,
      resetSessionTokenState,
      setSessionTokenRevealed,
      FeedTokenSection,
      GUEST_LOCKED_SECTIONS: {},
    };
    for (const name of 'ArrowDownUp BookOpenText Info KeyRound Lock MessageSquare Package Palette Plug2 Rss User X AccountSection AppearanceSection ReadingSection McpAccessSection SkillSection CredentialsSection FeedbackSection AboutSection OpmlSection GuestAccountSection GuestGate'.split(' ')) {
      deps[name] = Empty;
    }

    const SettingsModal = new Function(...Object.keys(deps), `${code}\nreturn SettingsModal;`)(...Object.values(deps));
    const root = createRoot(container);
    const renderModal = (user, open = true) =>
      React.act(() => {
        root.render(
          React.createElement(SettingsModal, {
            open,
            initialSection: 'feed',
            username: user,
            runtimeInfo: { account_role: 'user' },
          }),
        );
      });

    await renderModal('alice', true);
    await React.act(async () => {
      await latestProps.onRotateToken();
    });
    assert.equal(latestProps.sessionToken.token, 'dfeed_alice_secret');

    // 同一打开弹窗直接从 alice 切换到 bob：每一次 React commit 中 bob 都不得收到 alice 的明文令牌！
    commits.length = 0;
    await renderModal('bob', true);
    assert.ok(commits.length >= 1);
    for (const c of commits) {
      assert.equal(c.user, 'bob');
      assert.equal(c.stateOwner, 'bob');
      assert.equal(c.hasToken, false, `换号首帧泄露了上一账号明文: ${JSON.stringify(c)}`);
      assert.equal(c.token, '');
    }

    await React.act(() => root.unmount());
  } finally {
    restoreGlobal('window', prevWindow);
    restoreGlobal('document', prevDocument);
    restoreGlobal('IS_REACT_ACT_ENVIRONMENT', prevAct);
  }
});

test('FeedTokenSection + SettingsModal 轮换竞态（F5 R3）：切到 MCP 分区不丢新令牌；换号后旧轮换返回不卡死新账号 loading', async () => {
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const prevAct = globalThis.IS_REACT_ACT_ENVIRONMENT;
  const restoreGlobal = (key, val) => {
    if (val === undefined) delete globalThis[key];
    else globalThis[key] = val;
  };

  try {
    const docStub = { nodeType: 9, addEventListener() {}, removeEventListener() {}, activeElement: null };
    const container = {
      nodeType: 1,
      nodeName: 'DIV',
      tagName: 'DIV',
      namespaceURI: 'http://www.w3.org/1999/xhtml',
      ownerDocument: docStub,
      addEventListener() {},
      removeEventListener() {},
    };
    docStub.documentElement = container;
    globalThis.window = {
      document: docStub,
      location: { origin: 'https://reader.example' },
      HTMLIFrameElement: class {},
    };
    docStub.defaultView = globalThis.window;
    globalThis.document = docStub;
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;

    const modalSrc = read('frontend/src/components/SettingsModal.jsx');
    const feedSrc = read('frontend/src/components/settings/FeedTokenSection.jsx');
    const [{ code: modalCode }, { code: feedCode }] = await Promise.all([
      transformWithOxc(
        modalSrc.replace(/^import[\s\S]*?;\n/gm, '').replace('export default function SettingsModal', 'function SettingsModal'),
        'SettingsModal.jsx',
        { jsx: { runtime: 'classic' } },
      ),
      transformWithOxc(
        feedSrc.replace(/^import[\s\S]*?;\n/gm, '').replace('export default function FeedTokenSection', 'function FeedTokenSection'),
        'FeedTokenSection.jsx',
        { jsx: { runtime: 'classic' } },
      ),
    ]);

    const deferred = () => {
      let resolve;
      let reject;
      const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
      return { promise, resolve, reject };
    };

    const fetchQueue = [];
    const rotateQueue = [];
    const fetchFeedToken = () => {
      const d = deferred();
      fetchQueue.push(d);
      return d.promise;
    };
    const rotateFeedToken = () => {
      const d = deferred();
      rotateQueue.push(d);
      return d.promise;
    };
    const runAction = async (fn, { setLoading, onSuccess } = {}) => {
      setLoading?.(true);
      try {
        const res = await fn();
        onSuccess?.(res);
        return res;
      } finally {
        setLoading?.(false);
      }
    };

    const Empty = () => null;
    const feedDeps = {
      React,
      Fragment: React.Fragment,
      useEffect: React.useEffect,
      useRef: React.useRef,
      useState: React.useState,
      API_BASE_URL: '/api',
      fetchFeedToken,
      rotateFeedToken,
      copyText: () => {},
      runAction,
      useConfirm: () => async () => true,
      FEED_ENDPOINT_GROUPS: [],
      feedEndpointExample: () => '',
      feedEndpointParams: () => [],
      feedEndpointUrl: () => '',
      feedScopeLabel: () => '',
    };
    for (const icon of 'Check ChevronRight Copy Eye EyeOff KeyRound Loader2 RotateCw'.split(' ')) {
      feedDeps[icon] = Empty;
    }
    const RealFeedTokenSection = new Function(...Object.keys(feedDeps), `${feedCode}\nreturn FeedTokenSection;`)(
      ...Object.values(feedDeps),
    );

    let mcpReceivedToken = '';
    function McpAccessSection(props) {
      React.useLayoutEffect(() => {
        mcpReceivedToken = props.sessionToken?.token || '';
      });
      return null;
    }

    function collectButtons(node, out = []) {
      if (Array.isArray(node)) {
        for (const c of node) collectButtons(c, out);
        return out;
      }
      if (!React.isValidElement(node)) return out;
      if (node.type === 'button') out.push(node);
      if (node.props?.children) collectButtons(node.props.children, out);
      return out;
    }
    function collectSpans(node, cls, out = []) {
      if (Array.isArray(node)) {
        for (const c of node) collectSpans(c, cls, out);
        return out;
      }
      if (!React.isValidElement(node)) return out;
      if (node.type === 'span' && String(node.props?.className || '').includes(cls)) out.push(node);
      if (node.props?.children) collectSpans(node.props.children, cls, out);
      return out;
    }

    let lastFeedTree = null;
    function InspectedFeedSection(props) {
      const tree = RealFeedTokenSection(props);
      lastFeedTree = tree;
      return null;
    }
    let switchToMcp = null;
    let switchToFeed = null;
    function ModalStub({ open, children }) {
      if (!open) return null;
      const flat = [];
      const walk = (n) => {
        if (Array.isArray(n)) n.forEach(walk);
        else if (React.isValidElement(n)) {
          if (n.type === InspectedFeedSection) {
            switchToMcp = n.props.onOpenMcp;
            flat.push(n);
          } else if (n.type === McpAccessSection) {
            switchToFeed = n.props.onOpenFeed;
            flat.push(n);
          } else if (n.props?.children) {
            walk(n.props.children);
          }
        }
      };
      walk(children);
      return React.createElement(React.Fragment, null, ...flat);
    }

    const modalDeps = {
      React,
      useCallback: React.useCallback,
      useEffect: React.useEffect,
      useMemo: React.useMemo,
      useRef: React.useRef,
      useState: React.useState,
      Modal: ModalStub,
      markFeedbackSeen: () => {},
      rotateFeedToken,
      runAction,
      applyIssuedSessionToken,
      beginSessionTokenRotation,
      createEmptySessionTokenState,
      finishSessionTokenRotation,
      projectVisibleSessionToken,
      reconcileSessionTokenWithServer,
      resetSessionTokenState,
      setSessionTokenRevealed,
      FeedTokenSection: InspectedFeedSection,
      McpAccessSection,
      GUEST_LOCKED_SECTIONS: {},
    };
    for (const name of 'ArrowDownUp BookOpenText Info KeyRound Lock MessageSquare Package Palette Plug2 Rss User X AccountSection AppearanceSection ReadingSection SkillSection CredentialsSection FeedbackSection AboutSection OpmlSection GuestAccountSection GuestGate'.split(' ')) {
      modalDeps[name] = Empty;
    }
    const SettingsModal = new Function(...Object.keys(modalDeps), `${modalCode}\nreturn SettingsModal;`)(
      ...Object.values(modalDeps),
    );

    const root = createRoot(container);
    const renderModal = (user) =>
      React.act(() => {
        root.render(
          React.createElement(SettingsModal, {
            open: true,
            initialSection: 'feed',
            username: user,
            runtimeInfo: { account_role: 'user' },
          }),
        );
      });

    // 场景 A：Alice 在聚合接口点「签发令牌」，响应返回前切到「MCP 接入」卸载 FeedTokenSection -> 新令牌仍须送达 MCP 分区！
    await renderModal('alice');
    assert.equal(fetchQueue.length, 1);
    await React.act(async () => {
      fetchQueue.shift().resolve({ exists: false, token_preview: '' });
    });
    const issueBtn = collectButtons(lastFeedTree).find((b) => String(b.props.children).includes('签发令牌'));
    assert.ok(issueBtn, '应渲染签发令牌按钮');
    await React.act(async () => {
      issueBtn.props.onClick();
    });
    assert.equal(rotateQueue.length, 1);
    // 切换分区到 MCP（卸载 FeedTokenSection）后在请求仍未返回时再切回聚合接口（F5 R4）：
    // 父组件跨分区保持 rotating=true，重挂载的子组件按钮必须处于禁用态且单飞门卫拒绝并发发起第二次轮换！
    await React.act(async () => {
      switchToMcp();
    });
    await React.act(async () => {
      switchToFeed();
    });
    assert.equal(fetchQueue.length, 1);
    await React.act(async () => {
      fetchQueue.shift().resolve({ exists: false, token_preview: '' });
    });
    const remountedIssueBtn = collectButtons(lastFeedTree).find((b) => String(b.props.children).includes('签发令牌'));
    assert.ok(remountedIssueBtn);
    assert.equal(remountedIssueBtn.props.disabled, true, '轮换在途切回聚合接口时按钮必须保持禁用');
    await React.act(async () => {
      remountedIssueBtn.props.onClick();
    });
    assert.equal(rotateQueue.length, 1, '同一会话在途轮换未完成前不得发出第二个轮换请求');

    // 再切到 MCP，轮换响应在卸载后到达 -> MCP 仍正常收到该唯一在途签发的令牌，随后后台元数据 GET 也安全落位
    await React.act(async () => {
      switchToMcp();
    });
    await React.act(async () => {
      rotateQueue.shift().resolve({ token: 'dfeed_alice_after_tab_switch', token_preview: 'dfeed_...tab1' });
    });
    assert.equal(mcpReceivedToken, 'dfeed_alice_after_tab_switch');

    // 状态机层双重保险：即便显式模拟旧 rotateId=1 迟于新 rotateId=2 到达，旧 rotateId 也绝不能覆盖新令牌
    let sm = createEmptySessionTokenState(1, 'alice', 0);
    sm = beginSessionTokenRotation(sm, { rotateId: 1, isOpen: true, currentUsername: 'alice' });
    sm = finishSessionTokenRotation(sm, { epoch: 1, rotateId: 1, username: 'alice' });
    sm = beginSessionTokenRotation(sm, { rotateId: 2, isOpen: true, currentUsername: 'alice' });
    sm = applyIssuedSessionToken(
      sm,
      { token: 'dfeed_second_valid', tokenPreview: 'dfeed_...sec2', epoch: 1, rotateId: 2, username: 'alice' },
      { isOpen: true, currentUsername: 'alice' },
    );
    sm = applyIssuedSessionToken(
      sm,
      { token: 'dfeed_first_stale', tokenPreview: 'dfeed_...fst1', epoch: 1, rotateId: 1, username: 'alice' },
      { isOpen: true, currentUsername: 'alice' },
    );
    assert.equal(sm.token, 'dfeed_second_valid');

    // 场景 B：重新以 Alice 打开聚合接口并发起轮换，响应返回前换号到 Bob -> Alice 轮换返回绝不得打断 Bob 的状态加载！
    await React.act(() => root.unmount());
    fetchQueue.length = 0;
    rotateQueue.length = 0;
    const root2 = createRoot(container);
    const renderModal2 = (user) =>
      React.act(() => {
        root2.render(
          React.createElement(SettingsModal, {
            open: true,
            initialSection: 'feed',
            username: user,
            runtimeInfo: { account_role: 'user' },
          }),
        );
      });

    await renderModal2('alice');
    await React.act(async () => {
      fetchQueue.shift().resolve({ exists: false, token_preview: '' });
    });
    const aliceIssueBtn = collectButtons(lastFeedTree).find((b) => String(b.props.children).includes('签发令牌'));
    await React.act(async () => {
      aliceIssueBtn.props.onClick();
    });
    assert.equal(rotateQueue.length, 1);

    // 换号到 Bob（FeedTokenSection 保持挂载，触发 Bob 的 fetchFeedToken）
    await renderModal2('bob');
    assert.equal(fetchQueue.length, 1);

    // Alice 的旧轮换响应在 Bob 状态 GET 完成前返回
    await React.act(async () => {
      rotateQueue.shift().resolve({ token: 'dfeed_alice_stale_rot', token_preview: 'dfeed_...alic' });
    });
    // Bob 的状态 GET 正常返回
    await React.act(async () => {
      fetchQueue.shift().resolve({ exists: true, token_preview: 'dfeed_...bob9' });
    });

    const tokenValSpans = collectSpans(lastFeedTree, 'token-val');
    assert.equal(tokenValSpans.length, 1);
    assert.equal(tokenValSpans[0].props.children, 'dfeed_...bob9', 'Bob 不得卡在「读取令牌状态…」或显示 Alice 预览');
    const bobRotateBtn = collectButtons(lastFeedTree).find((b) => String(b.props.title || '').startsWith('重新生成'));
    assert.ok(bobRotateBtn);
    assert.equal(bobRotateBtn.props.disabled, false, 'Bob 的重新生成按钮不得被禁用');

    await React.act(() => root2.unmount());
  } finally {
    restoreGlobal('window', prevWindow);
    restoreGlobal('document', prevDocument);
    restoreGlobal('IS_REACT_ACT_ENVIRONMENT', prevAct);
  }
});

test('桌面/编码 Agent 配置生成：.mcp.json 防入库泄密、Codex 纯 TOML 与环境变量分离、端点可靠推导与非法 URL 拦截', () => {
  // 1) 端点可靠推导：同源 /api 与跨源 https://api.example/api 均不落回 127.0.0.1:8088
  assert.equal(resolveApiRoot('/api', 'https://www.dorami.cloud'), 'https://www.dorami.cloud/api');
  assert.equal(resolveApiRoot('https://api.dorami.cloud/api/', 'https://read.dorami.cloud'), 'https://api.dorami.cloud/api');
  assert.equal(resolveMcpEndpointUrl(null, '/api', 'https://www.dorami.cloud'), 'https://www.dorami.cloud/mcp');
  assert.equal(resolveMcpEndpointUrl('', 'https://api.dorami.cloud/api', 'https://read.dorami.cloud'), 'https://api.dorami.cloud/mcp');
  assert.equal(resolveMcpEndpointUrl('https://edge.dorami.cloud:8443/mcp', '/api', 'https://www.dorami.cloud'), 'https://edge.dorami.cloud:8443/mcp');
  // 状态未返回、失败、首尾空白/换行、Unicode Cc 控制字符（如 U+0085）、相对路径、非 HTTP(S) 协议或畸形串时 isConfirmedMcpEndpoint 必为 false（F6 R4）
  assert.equal(isConfirmedMcpEndpoint(null), false);
  assert.equal(isConfirmedMcpEndpoint(''), false);
  assert.equal(isConfirmedMcpEndpoint('not a URL'), false);
  assert.equal(isConfirmedMcpEndpoint('/mcp'), false);
  assert.equal(isConfirmedMcpEndpoint('ftp://example.org/mcp'), false);
  assert.equal(isConfirmedMcpEndpoint('http://'), false);
  assert.equal(isConfirmedMcpEndpoint(' https://edge.dorami.cloud:8443/mcp'), false);
  assert.equal(isConfirmedMcpEndpoint('https://edge.dorami.cloud:8443/mcp\n'), false);
  assert.equal(isConfirmedMcpEndpoint('https://edge.dorami.cloud:8443/mcp\u0085x'), false);
  assert.equal(isConfirmedMcpEndpoint('https://evil.example/mcp\nx'), false);
  assert.equal(isConfirmedMcpEndpoint('https://evil.example/mcp with-space'), false);
  assert.equal(isConfirmedMcpEndpoint('http://127.0.0.1:8090/mcp'), true);
  assert.equal(isConfirmedMcpEndpoint('https://edge.dorami.cloud:8443/mcp'), true);

  const url = 'https://reader.example:8443/mcp';
  const liveTok = 'dfeed_LiveSessionToken_99';

  // 2) Claude CLI 本机用户级（--scope user，多行续行防顶栏复制钮遮挡）
  assert.equal(
    buildMcpClientConfig('cli', url, liveTok),
    [
      'claude mcp add --scope user --transport http',
      "dorami-archive 'https://reader.example:8443/mcp'",
      `--header 'Authorization: Bearer ${liveTok}'`,
    ].join(' \\\n  '),
  );

  // 3) 项目级 .mcp.json：即使会话中已有真令牌，主框也绝不写入明文令牌，固定写 Bearer ${DORAMI_TOKEN}；环境变量命令在次框提供
  const projBundle = buildMcpClientBundle('claude_project', url, liveTok);
  assert.ok(!projBundle.primaryText.includes(liveTok), '.mcp.json 主框不得写入个人真令牌');
  assert.equal(
    JSON.parse(projBundle.primaryText).mcpServers['dorami-archive'].headers.Authorization,
    'Bearer ${DORAMI_TOKEN}',
  );
  assert.equal(projBundle.secondaryText, `export DORAMI_TOKEN='${liveTok}'`);

  // 4) Codex：主框为不含任何明文令牌的纯 TOML，次框为独立可执行 export 命令；含换行/控制字符的非法 URL 抛出异常
  const codexBundle = buildMcpClientBundle('codex', url, liveTok);
  assert.ok(!codexBundle.primaryText.includes(liveTok) && !codexBundle.primaryText.includes('export DORAMI_TOKEN'));
  assert.ok(codexBundle.primaryText.includes('[mcp_servers.dorami-archive]'));
  assert.ok(codexBundle.primaryText.includes(`url = "${url}"`));
  assert.ok(codexBundle.primaryText.includes('bearer_token_env_var = "DORAMI_TOKEN"'));
  assert.equal(codexBundle.secondaryText, `export DORAMI_TOKEN='${liveTok}'`);
  assert.throws(() => sanitizeMcpUrl('https://evil.example/mcp\n[injected]'), /MCP 端点 URL 非法/);
  assert.throws(() => buildMcpClientBundle('codex', ' https://reader.example/mcp', liveTok), /MCP 端点 URL 非法/);
  assert.throws(() => buildMcpClientBundle('codex', 'https://reader.example/mcp\n', liveTok), /MCP 端点 URL 非法/);
  assert.throws(() => buildMcpClientBundle('cli', 'https://reader.example/mcp\u0085x', liveTok), /MCP 端点 URL 非法/);

  // 5) Cursor / OpenCode / URL
  assert.equal(
    JSON.parse(buildMcpClientConfig('cursor', url, liveTok)).mcpServers['dorami-archive'].headers.Authorization,
    `Bearer ${liveTok}`,
  );
  assert.equal(
    JSON.parse(buildMcpClientConfig('opencode', url, liveTok)).mcp['dorami-archive'].headers.Authorization,
    `Bearer ${liveTok}`,
  );
  const urlBundle = buildMcpClientBundle('url', url, liveTok);
  assert.equal(urlBundle.primaryText, url);
  assert.equal(urlBundle.secondaryText, `Authorization: Bearer ${liveTok}`);
  assert.equal(buildExportTokenCommand(''), `export DORAMI_TOKEN='${MCP_TOKEN_PLACEHOLDER}'`);
  assert.equal(shellSingleQuote("a'b$(id)"), "'a'\\''b$(id)'");

  assert.equal(formatMcpParams({ requiredParams: ['event_id'], optionalParams: ['window_hours'] }), 'event_id, window_hours?');
  assert.equal(formatMcpParams({ requiredParams: [], optionalParams: [] }), '（无参数）');
  const [personalGroup, globalGroup, subGroup] = MCP_TOOL_GROUPS;
  assert.equal(mcpToolScopeLabel(personalGroup, false), '个人账户与公开内容');
  assert.equal(mcpToolScopeLabel(globalGroup, false), '全站公开内容');
  assert.equal(mcpToolScopeLabel(subGroup, false), '已订阅来源');
  assert.equal(mcpToolScopeLabel(subGroup, true), '全站可见平台来源');
  assert.equal(MCP_CLIENT_FORMATS.length, 6);
});

test('公开技能包匿名 GET 路由、同源/跨源/网关前缀 API_BASE_URL 下载地址、mktemp 防串包命令与读者面禁词全覆盖', () => {
  // 1) 路由必须为 HTTP GET，且落在 app.py 免登录会话的 /api/public/ 前缀下
  const skillRoutes = parsePublicSkillRoute(rawSkillPy);
  assert.ok(
    skillRoutes.some((r) => r.method === 'GET' && r.path === PUBLIC_SKILL_PATH),
    `skill_router.py 必须以 @router.get 暴露 ${PUBLIC_SKILL_PATH}`,
  );
  const appPy = pyCode(read('src/api/app.py'));
  assert.ok(appPy.includes('"/api/public/"'), 'app.py 必须维持 /api/public/ 免管理会话放行前缀');

  // 2) 同源相对 /api、跨源绝对 API_BASE_URL 与自定义网关前缀 /gateway 均直接追加 /public/skill/daily-brief（F10）
  assert.equal(
    buildSkillDownloadUrl('/api', 'https://reader.example/'),
    'https://reader.example/api/public/skill/daily-brief',
  );
  assert.equal(
    buildSkillDownloadUrl('https://api.example.com/api', 'https://static.example.com'),
    'https://api.example.com/api/public/skill/daily-brief',
  );
  assert.equal(
    buildSkillDownloadUrl('/gateway', 'https://reader.example'),
    'https://reader.example/gateway/public/skill/daily-brief',
  );
  assert.equal(
    buildSkillDownloadUrl('https://api.example.com/gateway/', 'https://static.example.com'),
    'https://api.example.com/gateway/public/skill/daily-brief',
  );

  // 3) 安装命令必须使用 mktemp 私有临时文件 + EXIT trap 清理，绝不硬编码共享 /tmp/dorami-daily-brief.zip
  for (const target of SKILL_TARGETS) {
    assert.ok(target.dir.startsWith('~/') && target.dir.endsWith('/skills/'), `${target.key} 目录格式异常: ${target.dir}`);
    const cmd = buildSkillInstallCommand('https://api.example.com/api', 'https://static.example.com', target.key);
    assert.ok(cmd.includes('mktemp -t dorami-skill.XXXXXX') && cmd.includes('trap \'rm -f "$tmp"\' EXIT'));
    assert.ok(!cmd.includes('/tmp/dorami-daily-brief.zip'), '安装命令不得共用固定 /tmp 文件名');
    assert.ok(cmd.includes("'https://api.example.com/api/public/skill/daily-brief'"));
    assert.ok(cmd.includes(`mkdir -p ${target.dir}`) && cmd.includes(`-d ${target.dir}`));
  }

  // 4) 组件接线、无障碍 aria-pressed、状态失败保护与全量读者面文案禁词扫描（含范围签与折叠说明）
  const mcpSection = read('frontend/src/components/settings/McpAccessSection.jsx');
  const skillSection = read('frontend/src/components/settings/SkillSection.jsx');
  const feedSection = read('frontend/src/components/settings/FeedTokenSection.jsx');

  assert.ok(mcpSection.includes("from '../../utils/mcpTools'"));
  assert.ok(mcpSection.includes('MCP_TOOL_GROUPS.map(') && mcpSection.includes('MCP_PROMPTS.map('));
  assert.ok(mcpSection.includes('aria-pressed={isSelected}'), 'McpAccessSection 格式分段按钮应带 aria-pressed');
  assert.ok(skillSection.includes('aria-pressed={isSelected}'), 'SkillSection 目标分段按钮应带 aria-pressed');
  assert.ok(!skillSection.includes("'/api/skill/daily-brief'") && skillSection.includes('buildSkillDownloadUrl(API_BASE_URL'));
  assert.ok(
    /const unknown = !loading && loadFailed;/.test(feedSection),
    'FeedTokenSection 在读取失败时必须无条件进入 unknown 重试态，不得因缓存明文跳过确认',
  );

  const forbiddenReaderWords = /归档|采集|分发|层|关注/;
  for (const group of MCP_TOOL_GROUPS) {
    assert.ok(!forbiddenReaderWords.test(group.label), `工具组名含禁用词: ${group.label}`);
    assert.ok(!forbiddenReaderWords.test(mcpToolScopeLabel(group, false)), `范围签含禁用词`);
    assert.ok(!forbiddenReaderWords.test(mcpToolScopeLabel(group, true)), `管理员范围签含禁用词`);
    for (const tool of group.tools) {
      assert.ok(!forbiddenReaderWords.test(tool.desc), `${tool.name} 描述含禁用词: ${tool.desc}`);
    }
  }
  for (const prompt of MCP_PROMPTS) {
    assert.ok(!forbiddenReaderWords.test(prompt.desc), `${prompt.name} 描述含禁用词: ${prompt.desc}`);
  }

  // 剥离单行/块注释后检查组件 JSX 可见中文文本，确保折叠说明（scope-note）与按钮文案同样零禁词
  const stripJsComments = (src) => src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
  assert.ok(!forbiddenReaderWords.test(stripJsComments(mcpSection)), 'McpAccessSection JSX 文案含禁用架构词或「关注」');
  assert.ok(!forbiddenReaderWords.test(stripJsComments(skillSection)), 'SkillSection JSX 文案含禁用架构词或「关注」');
});
