import { Fragment, useEffect, useRef, useState } from 'react';
import { Check, ChevronRight, Copy } from 'lucide-react';
import { fetchMcpStatus, toggleMcp } from '../../api';
import { API_BASE_URL } from '../../config';
import { copyText } from '../../utils/clipboard';
import { runAction } from '../../utils/runAction';
import {
  MCP_CLIENT_FORMATS,
  MCP_PROMPTS,
  MCP_TOKEN_PLACEHOLDER,
  MCP_TOOLS,
  MCP_TOOL_GROUPS,
  buildMcpClientBundle,
  formatMcpParams,
  isConfirmedMcpEndpoint,
  mcpToolScopeLabel,
  resolveMcpEndpointUrl,
} from '../../utils/mcpTools';

/** 复制小钮：图标随复制状态在 Copy / Check 间切换。 */
function CopyBtn({ text, label, copiedKey, itemKey, onCopy, title, disabled = false }) {
  return (
    <button
      type="button"
      className="copybtn"
      title={title || `复制${label}`}
      onClick={() => onCopy(text, itemKey, label)}
      disabled={disabled || !text}
    >
      {copiedKey === itemKey ? <Check /> : <Copy />}
    </button>
  );
}

/** 单行 MCP 工具或 Prompt（复用同一行渲染以保持说明位单一出处）。 */
function McpEntryRow({ entry }) {
  const params = formatMcpParams(entry);
  return (
    <div className="tool-row">
      <span className="tool-name">{entry.name}</span>
      <span className="tool-desc">
        {entry.desc}
        <span className="p" title={params}>{params}</span>
      </span>
      <span />
    </div>
  );
}

/**
 * MCP 接入（设置柜·接入集成组）：端点 + 桌面/编码 Agent 客户端配置 + 13 工具分组清单 + 4 快捷提示词。
 * - canManage（管理台界面的 admin）控制启停开关；adminScope（账号真实角色）统一决定取数范围标签与范围说明；
 * - 若会话内已签发明文令牌但用户在「聚合接口」点了隐藏（revealed=false），屏上仅渲染脱敏预览，点复制按钮仍复制完整可用配置；
 * - 状态尚未确认前禁用配置复制，端点回退由 API_BASE_URL + 当前站点 origin 推导（绝不盲退到 127.0.0.1:8088）。
 */
export default function McpAccessSection({
  showToast,
  canManage = false,
  adminScope = false,
  sessionToken = null,
  onOpenFeed,
}) {
  const [status, setStatus] = useState(null);
  const [statusLoadFailed, setStatusLoadFailed] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [codeKind, setCodeKind] = useState('cli');
  const [stoppedConfigOpen, setStoppedConfigOpen] = useState(false);
  const [copiedKey, setCopiedKey] = useState('');
  const [toggling, setToggling] = useState(false);

  const showToastRef = useRef(showToast);
  useEffect(() => { showToastRef.current = showToast; }, [showToast]);

  useEffect(() => {
    let mounted = true;
    setStatusLoadFailed(false);
    fetchMcpStatus()
      .then((data) => {
        if (mounted) {
          setStatus(data);
          setStatusLoadFailed(false);
        }
      })
      .catch(() => {
        if (mounted) {
          setStatus(null);
          setStatusLoadFailed(true);
        }
      });
    return () => { mounted = false; };
  }, [reloadKey]);

  const retryStatusLoad = () => {
    setStatus(null);
    setStatusLoadFailed(false);
    setReloadKey((k) => k + 1);
  };

  useEffect(() => {
    const handleMcpChanged = (event) => {
      setStatus((prev) => (prev ? { ...prev, enabled: event.detail?.enabled ?? false } : prev));
    };
    window.addEventListener('dorami-mcp-changed', handleMcpChanged);
    return () => window.removeEventListener('dorami-mcp-changed', handleMcpChanged);
  }, []);

  const handleToggle = async () => {
    setToggling(true);
    try {
      const data = await toggleMcp();
      setStatus((prev) => ({ ...(prev || {}), enabled: data.enabled }));
      window.dispatchEvent(new CustomEvent('dorami-mcp-changed', { detail: { enabled: data.enabled } }));
      showToastRef.current?.(data.enabled ? '已启动 MCP 服务' : '已停止 MCP 服务', data.enabled ? 'success' : 'info');
    } catch {
      showToastRef.current?.('切换失败,请重试', 'error');
    } finally {
      setToggling(false);
    }
  };

  const handleCopy = (text, key, label) => runAction(() => copyText(text), {
    showToast: (m, t) => showToastRef.current?.(m, t),
    success: `已复制 ${label}`,
    error: '复制失败，请手动选择文本复制',
    onSuccess: () => { setCopiedKey(key); setTimeout(() => setCopiedKey(''), 1600); },
  });

  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const endpointConfirmed = isConfirmedMcpEndpoint(status?.url);
  const mcpUrl = resolveMcpEndpointUrl(status?.url, API_BASE_URL, origin);
  const activeFormat = MCP_CLIENT_FORMATS.find((item) => item.key === codeKind) || MCP_CLIENT_FORMATS[0];

  const livePlainToken = sessionToken?.token || '';
  const screenToken = livePlainToken
    ? (sessionToken?.revealed ? livePlainToken : (sessionToken?.tokenPreview || MCP_TOKEN_PLACEHOLDER))
    : '';
  const displayBundle = buildMcpClientBundle(activeFormat.key, mcpUrl, screenToken);
  const copyBundle = buildMcpClientBundle(activeFormat.key, mcpUrl, livePlainToken);

  const enabled = status?.enabled ?? false;
  const mcpStamp = statusLoadFailed
    ? { cls: 'stamp-bad', label: '读取失败' }
    : status === null
      ? { cls: 'stamp-idle', label: '检测中' }
      : enabled
        ? { cls: 'stamp-ok', label: '运行中' }
        : { cls: 'stamp-bad', label: '已停止' };
  const showConfig = enabled || stoppedConfigOpen;
  const copyProps = { copiedKey, onCopy: handleCopy, disabled: !endpointConfirmed };

  const configBlock = (
    <>
      <div className="endpoint">
        <span className="endpoint-method">POST</span>
        <span className="endpoint-url" title={mcpUrl}>{mcpUrl}</span>
        <CopyBtn text={mcpUrl} label="MCP 端点" itemKey="mcp-endpoint" {...copyProps} />
      </div>
      <div className="codeblock">
        {displayBundle.primaryText}
        <CopyBtn
          text={copyBundle.primaryText}
          label={activeFormat.copyLabel}
          itemKey="mcp-code-primary"
          {...copyProps}
        />
      </div>
      {displayBundle.secondaryText && (
        <div className="codeblock">
          {displayBundle.secondaryText}
          <CopyBtn
            text={copyBundle.secondaryText}
            label={activeFormat.secondaryCopyLabel || '环境变量命令'}
            itemKey="mcp-code-secondary"
            {...copyProps}
          />
        </div>
      )}
    </>
  );

  return (
    <div>
      <div className="card-head">
        <span className="sett-lbl">MCP 服务</span>
        {statusLoadFailed ? (
          <>
            <span className={`stamp ${mcpStamp.cls}`}>{mcpStamp.label}</span>
            <button type="button" className="action-button action-button-secondary min-h-[32px] px-3 text-xs" onClick={retryStatusLoad}>重试</button>
          </>
        ) : canManage ? (
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label="MCP 服务开关"
            disabled={toggling || status === null}
            onClick={handleToggle}
            className={`ledger-switch ${enabled ? 'is-on' : ''}`}
          />
        ) : (
          <span className={`stamp ${mcpStamp.cls}`}>{mcpStamp.label}</span>
        )}
        {showConfig && (
          <span className="mini-seg" style={{ marginLeft: 'auto' }} role="group" aria-label="配置格式">
            {MCP_CLIENT_FORMATS.map((fmt) => {
              const isSelected = activeFormat.key === fmt.key;
              return (
                <button
                  key={fmt.key}
                  type="button"
                  aria-pressed={isSelected}
                  className={`mini-seg-btn ${isSelected ? 'is-on' : ''}`}
                  onClick={() => setCodeKind(fmt.key)}
                >
                  {fmt.label}
                </button>
              );
            })}
          </span>
        )}
      </div>

      {enabled ? configBlock : (
        <>
          <button
            type="button"
            className="integ-collapse-btn"
            onClick={() => setStoppedConfigOpen((o) => !o)}
            aria-expanded={stoppedConfigOpen}
          >
            <ChevronRight
              style={{ transform: stoppedConfigOpen ? 'rotate(90deg)' : 'none', transition: 'transform var(--motion-fast) var(--motion-ease)' }}
            />
            {statusLoadFailed
              ? '状态读取失败，查看配置模板（确认端点后可复制）'
              : status === null
                ? '正在检测服务状态…'
                : 'MCP 已停止，查看接入配置（地址与示例）'}
          </button>
          {stoppedConfigOpen && configBlock}
        </>
      )}

      <div className="targets">
        {activeFormat.targets.map((t) => <span key={t} className="target-chip">{t}</span>)}
        {onOpenFeed && (
          <button type="button" className="sett-link inline-flex items-center gap-0.5" style={{ marginLeft: 'auto' }} onClick={onOpenFeed}>
            聚合接口令牌 <ChevronRight className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      <div className="tools-head">
        <span className="tools-title">可用工具</span>
        <span className="tools-n">{MCP_TOOLS.length}</span>
      </div>
      {MCP_TOOL_GROUPS.map((group) => (
        <Fragment key={group.key}>
          <div className="ep-group">
            <span className="sett-lbl">{group.label}</span>
            <span className="target-chip">{mcpToolScopeLabel(group, adminScope)}</span>
          </div>
          <div className="tools">
            {group.tools.map((tool) => (
              <McpEntryRow key={tool.name} entry={tool} />
            ))}
          </div>
        </Fragment>
      ))}

      <div className="tools-head">
        <span className="tools-title">快捷提示词</span>
        <span className="tools-n">{MCP_PROMPTS.length}</span>
      </div>
      <div className="tools">
        {MCP_PROMPTS.map((prompt) => (
          <McpEntryRow key={prompt.name} entry={prompt} />
        ))}
      </div>

      <details className="scope-note">
        <summary>启停与取数范围</summary>
        {adminScope ? (
          <p>
            MCP 服务随后端进程启停（全部工具均为纯只读，已声明 <code className="font-mono">readOnlyHint</code>）。「个人偏好与早报」「全站热点与精选」要求 <code className="font-mono">dfeed_</code> 个人聚合令牌（<code className="font-mono">list_sources</code> 可直接列公开来源目录），并自动剔除隐藏来源与带私有凭据的来源；「订阅检索与播客」同时支持 <code className="font-mono">dfeed_</code> 与 <code className="font-mono">dsub_</code>，其中管理员的 <code className="font-mono">dfeed_</code> 令牌在文章浏览、搜索、单篇与上下文工具中覆盖全站未隐藏的平台来源（排除读者自定来源，不按凭据属性过滤，交出令牌前请留意），而播客原稿检索仍会排除带私有凭据的来源。
          </p>
        ) : (
          <p>
            MCP 服务由管理员统一开启，全部工具均为纯只读。「个人偏好与早报」「全站热点与精选」与播客原稿检索使用你的 <code className="font-mono">dfeed_</code> 令牌，并自动排除隐藏来源与带私有凭据的来源（<code className="font-mono">list_sources</code> 可直接列公开来源目录）；文章浏览、搜索、单篇与上下文工具返回你本人已订阅的全部可见来源（含你本人订阅的自定来源，交出令牌前请留意其可读范围）。
          </p>
        )}
      </details>
    </div>
  );
}
