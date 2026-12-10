import { Fragment, useEffect, useRef, useState } from 'react';
import { Check, ChevronRight, Copy, Eye, EyeOff, KeyRound, Loader2, RotateCw } from 'lucide-react';
import { API_BASE_URL } from '../../config';
import { fetchFeedToken } from '../../api';
import { copyText } from '../../utils/clipboard';
import { runAction } from '../../utils/runAction';
import { useConfirm } from '../../hooks/useConfirm';
import {
  FEED_ENDPOINT_GROUPS,
  feedEndpointExample,
  feedEndpointParams,
  feedEndpointUrl,
  feedScopeLabel,
} from '../../utils/feedEndpoints';

function apiRoot() {
  const base = API_BASE_URL.startsWith('http') ? API_BASE_URL : `${window.location.origin}${API_BASE_URL}`;
  return base.replace(/\/$/, '');
}

/**
 * 聚合接口（设置柜·接入集成组）：一枚 dfeed_ 令牌能调的全部 HTTP 接口，适合 RSS 工具与脚本。
 * 明文令牌与显示/隐藏态由父组件 SettingsModal 单点持有（带会话 epoch 与账号校验）：
 * - 签发中若弹窗关闭或切换账号，迟到的签发响应不会回写；
 * - 重进本分区若状态读取失败，一律只展示「读取失败 + 重试」，绝不允许跳过确认直接轮换；
 * - 若另一标签页已轮换令牌（服务端 token_preview 变化），自动清除本会话缓存的旧明文。
 */
export default function FeedTokenSection({
  showToast,
  adminScope = false,
  username = '',
  sessionToken = null,
  onRotateToken,
  onToggleReveal,
  onServerTokenStatus,
  onOpenMcp,
}) {
  const confirm = useConfirm();
  const [feedToken, setFeedToken] = useState(null);
  const [loading, setLoading] = useState(true);
  // 读取失败 ≠ 未签发:不知道有没有令牌时不给签发或轮换入口,只给重试
  const [loadFailed, setLoadFailed] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [copiedKey, setCopiedKey] = useState('');
  const [openKey, setOpenKey] = useState('');
  const listRef = useRef(null);

  const plainToken = sessionToken?.token || '';
  const sessionTokenPreview = sessionToken?.tokenPreview || '';
  const revealed = Boolean(sessionToken?.revealed);
  const rotating = Boolean(sessionToken?.rotating);
  const currentEpoch = sessionToken?.epoch ?? 0;
  const currentIssueSeq = sessionToken?.issueSeq ?? 0;

  const mountedRef = useRef(true);
  const statusReqSeqRef = useRef(0);
  const sessionMetaRef = useRef({ epoch: currentEpoch, issueSeq: currentIssueSeq, username });
  useEffect(() => {
    sessionMetaRef.current = { epoch: currentEpoch, issueSeq: currentIssueSeq, username };
  }, [currentEpoch, currentIssueSeq, username]);

  const onServerStatusRef = useRef(onServerTokenStatus);
  useEffect(() => { onServerStatusRef.current = onServerTokenStatus; }, [onServerTokenStatus]);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(() => {
    const reqSeq = ++statusReqSeqRef.current;
    const { epoch: reqEpoch, issueSeq: reqIssueSeq } = sessionMetaRef.current;
    setFeedToken(null);
    setLoadFailed(false);
    setLoading(true);
    fetchFeedToken()
      .then((data) => {
        if (mountedRef.current && reqSeq === statusReqSeqRef.current) {
          setFeedToken(data);
          setLoadFailed(false);
          onServerStatusRef.current?.(data, { reqEpoch, reqIssueSeq });
        }
      })
      .catch((error) => {
        if (mountedRef.current && reqSeq === statusReqSeqRef.current) {
          setLoadFailed(true);
          showToast?.(error.message || '获取聚合接口令牌失败', 'error');
        }
      })
      .finally(() => {
        if (mountedRef.current && reqSeq === statusReqSeqRef.current) {
          setLoading(false);
        }
      });
  }, [showToast, reloadKey, username]);

  // 父组件完成轮换下发新令牌（currentIssueSeq 推进且持有当期明文）时，乐观更新本地预览并在后台刷新元数据。
  const prevSeenIssueSeqRef = useRef(currentIssueSeq);
  useEffect(() => {
    if (prevSeenIssueSeqRef.current === currentIssueSeq) return;
    prevSeenIssueSeqRef.current = currentIssueSeq;
    if (!plainToken) return;
    const reqEpoch = currentEpoch;
    const reqIssueSeq = currentIssueSeq;
    const reqUsername = username;
    setFeedToken((prev) => ({
      ...(prev || {}),
      exists: true,
      token_preview: sessionTokenPreview,
      last_used_at: null,
      usage_calls: 0,
    }));
    setLoadFailed(false);
    setLoading(false);
    const refreshSeq = ++statusReqSeqRef.current;
    fetchFeedToken()
      .then((data) => {
        if (
          mountedRef.current &&
          refreshSeq === statusReqSeqRef.current &&
          sessionMetaRef.current.epoch === reqEpoch &&
          sessionMetaRef.current.username === reqUsername
        ) {
          setFeedToken(data);
          onServerStatusRef.current?.(data, { reqEpoch, reqIssueSeq });
        }
      })
      .catch(() => {});
  }, [currentIssueSeq, currentEpoch, username, plainToken, sessionTokenPreview]);

  const retryLoad = () => { setLoading(true); setReloadKey((key) => key + 1); };

  const copy = (text, key, label) => runAction(() => copyText(text), {
    showToast,
    success: `已复制 ${label}`,
    error: '复制失败，请手动选择文本复制',
    onSuccess: () => { setCopiedKey(key); setTimeout(() => setCopiedKey(''), 1600); },
  });

  const handleRotate = () => {
    if (rotating) return Promise.resolve();
    // 作废当前分区早先在途的状态读取请求，交由父组件单飞执行轮换
    statusReqSeqRef.current += 1;
    return onRotateToken?.();
  };

  const exists = Boolean(feedToken?.exists);
  const previewText = (plainToken && sessionTokenPreview) || feedToken?.token_preview || sessionTokenPreview || '';
  const displayVal = loading
    ? '读取令牌状态…'
    : revealed && plainToken
      ? plainToken
      : (exists || plainToken)
        ? previewText
        : '';
  const issuedAt = feedToken?.created_at ? String(feedToken.created_at).slice(0, 10) : '';
  const lastUsed = feedToken?.last_used_at ? String(feedToken.last_used_at).slice(5, 16).replace('T', ' ') : '';
  const usedCalls = feedToken?.usage_calls || 0;
  const tokenMeta = [
    issuedAt && `签发于 ${issuedAt}`,
    lastUsed && `最近调用 ${lastUsed}`,
    lastUsed && usedCalls > 0 && `近 ${feedToken.usage_window_days} 天 ${usedCalls} 次`,
  ].filter(Boolean).join(' · ');

  // 状态未知（读取失败）时一律进入重试态，即便会话内曾缓存过明文也不放行无确认的轮换动作。
  const unknown = !loading && loadFailed;
  const unissued = !loading && !loadFailed && feedToken?.exists === false && !plainToken;
  const hasExistingOrIssued = exists || Boolean(plainToken);

  const requestRotate = async () => {
    if (unknown || loading || rotating) return;
    if (hasExistingOrIssued && !(await confirm('重新生成后，旧令牌立即失效。继续？'))) return;
    handleRotate();
  };

  const handleReveal = () => {
    if (!plainToken) {
      showToast?.('完整令牌仅在生成时显示一次，请点右侧「重新生成」获取新令牌', 'info');
      return;
    }
    onToggleReveal?.();
  };

  const handleCopyToken = () => {
    if (!plainToken) {
      showToast?.('完整令牌仅在生成时显示一次，请点「重新生成」获取新令牌后复制', 'info');
      return;
    }
    copy(plainToken, 'feed-token', '聚合接口令牌');
  };

  const handleToggle = (event, key) => {
    const isOpen = event.currentTarget.open;
    setOpenKey((prev) => (isOpen ? key : prev === key ? '' : prev));
  };

  useEffect(() => {
    if (openKey) listRef.current?.querySelector('.ep[open]')?.scrollIntoView({ block: 'nearest' });
  }, [openKey]);

  const copyInRow = (event, text, key, label) => {
    event.preventDefault();
    event.stopPropagation();
    copy(text, key, label);
  };

  const root = apiRoot();

  return (
    <div ref={listRef}>
      <div className="card-head">
        <span className="sett-lbl">个人聚合令牌</span>
        {onOpenMcp && (
          <button type="button" className="sett-link ml-auto inline-flex items-center gap-0.5 text-xs" onClick={onOpenMcp}>
            MCP 接入 <ChevronRight className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      {unissued ? (
        <button type="button" className="action-button action-button-primary min-h-[32px] px-3 text-xs" onClick={handleRotate} disabled={rotating}>
          {rotating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <KeyRound className="h-3.5 w-3.5" />} 签发令牌
        </button>
      ) : unknown ? (
        <div className="token-row">
          <span className="token-val">读取失败</span>
          <button type="button" className="action-button action-button-secondary min-h-[32px] px-3 text-xs" onClick={retryLoad}>重试</button>
        </div>
      ) : (
        <div className="token-row">
          <span className="token-val" title={revealed && plainToken ? plainToken : undefined}>{displayVal}</span>
          <button type="button" className="copybtn" title={revealed && plainToken ? '隐藏' : '显示'} onClick={handleReveal} disabled={!hasExistingOrIssued}>
            {revealed && plainToken ? <EyeOff /> : <Eye />}
          </button>
          <button type="button" className="copybtn" title="复制令牌" onClick={handleCopyToken} disabled={!hasExistingOrIssued}>
            {copiedKey === 'feed-token' ? <Check /> : <Copy />}
          </button>
          <button type="button" className="copybtn" title="重新生成（旧令牌立即失效）" onClick={requestRotate} disabled={rotating || loading}>
            {rotating ? <Loader2 className="animate-spin" /> : <RotateCw />}
          </button>
        </div>
      )}
      {exists && tokenMeta && <div className="token-meta">{tokenMeta}</div>}

      {FEED_ENDPOINT_GROUPS.map((group) => (
        <Fragment key={group.key}>
          <div className="ep-group">
            <span className="sett-lbl">{group.label}</span>
            <span className="target-chip">{feedScopeLabel(group, adminScope)}</span>
          </div>
          {group.endpoints.map((endpoint) => {
            const url = feedEndpointUrl(root, endpoint);
            const example = feedEndpointExample(root, endpoint);
            const urlKey = `url:${endpoint.key}`;
            const exampleKey = `example:${endpoint.key}`;
            return (
              <details key={endpoint.key} className="ep" open={openKey === endpoint.key} onToggle={(event) => handleToggle(event, endpoint.key)}>
                <summary className="endpoint">
                  <span className="endpoint-method">{endpoint.method}</span>
                  <span className="endpoint-url" title={url}>{url}</span>
                  <span className="endpoint-fmt">{endpoint.format}</span>
                  <button type="button" className="copybtn" title="复制接口地址" onClick={(event) => copyInRow(event, url, urlKey, '接口地址')}>
                    {copiedKey === urlKey ? <Check /> : <Copy />}
                  </button>
                </summary>
                <div className="ep-body">
                  <div className="ep-code">
                    <div className="ep-code-text">{example}</div>
                    <button type="button" className="copybtn" title="复制示例" onClick={() => copy(example, exampleKey, '调用示例')}>
                      {copiedKey === exampleKey ? <Check /> : <Copy />}
                    </button>
                  </div>
                  <div className="ep-params">
                    {feedEndpointParams(endpoint, adminScope).map(([name, desc]) => (
                      <p key={name}><code className="font-mono">{name}</code>：{desc}</p>
                    ))}
                  </div>
                </div>
              </details>
            );
          })}
        </Fragment>
      ))}
    </div>
  );
}
