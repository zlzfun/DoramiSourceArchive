import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowDownUp, BookOpenText, Info, KeyRound, Lock, MessageSquare, Package, Palette, Plug2, Rss, User, X } from 'lucide-react';
import Modal from './Modal';
import { markFeedbackSeen, rotateFeedToken } from '../api';
import { runAction } from '../utils/runAction';
import {
  applyIssuedSessionToken,
  beginSessionTokenRotation,
  createEmptySessionTokenState,
  finishSessionTokenRotation,
  projectVisibleSessionToken,
  reconcileSessionTokenWithServer,
  resetSessionTokenState,
  setSessionTokenRevealed,
} from '../utils/mcpTools';
import AccountSection from './settings/AccountSection';
import AppearanceSection from './settings/AppearanceSection';
import ReadingSection from './settings/ReadingSection';
import FeedTokenSection from './settings/FeedTokenSection';
import McpAccessSection from './settings/McpAccessSection';
import SkillSection from './settings/SkillSection';
import CredentialsSection from './settings/CredentialsSection';
import FeedbackSection from './settings/FeedbackSection';
import AboutSection from './settings/AboutSection';
import OpmlSection from './settings/OpmlSection';
import { GuestAccountSection, GuestGate } from './settings/GuestSections';
import { GUEST_LOCKED_SECTIONS } from '../utils/guestCopy';

// 设置面板(弹窗波→并入设置波):控制柜——左导航(分组灰签 + wash 块选中,全站轨语言)+ 右内容。
// 「接入集成」组(聚合接口/MCP 接入/技能包)自原接入集成页签并入,两种角色同享。
// 内容门控按「当前界面」而非仅账号角色(v3.19.2 排查拍板):管理能力(MCP 开关/凭据/
// 管理员文案)只在**管理台界面**出现——admin 经轨底切换进入阅读器时,设置柜与读者同观感,
// 不露管理面细节;「反馈与建议」只给读者账号(admin 不向自己反馈,两界面均不显)。
// initialSection 供深链(读者轨底/头像入口直落对应分区)。
// 外壳(遮罩关闭判定 / Esc / 焦点陷阱 / 滚动锁 / 退场动画)走共用 Modal(issue #104)。
// 游客(issue #213):「账户」换游客卡 + 登录;OPML / 反馈 / 接入集成挂小锁,分区内容换登录入口,不发请求。
// 页头只写分区名(issue #291):原先每个分区名后面跟一句副标题,十句都只是把分区名展开说一遍。

export default function SettingsModal({ open, initialSection, onClose, theme, onThemeChange, runtimeInfo, readerSurface = false, username, avatar, onUserUpdated, onLogout, showToast, feedbackUnread = 0, onFeedbackSeen, onOpenAdminPodcast, onOpenAdminSync, onOpenAdminXQuota, onGuestLogin }) {
  const collectorEnabled = Boolean(runtimeInfo?.collector_enabled);
  const accountRole = runtimeInfo?.account_role;
  const isAdmin = accountRole === 'admin';
  const isGuest = accountRole === 'guest';
  // 管理台观感:admin 账号且当前在管理台界面。admin 切到阅读器时按读者观感呈现。
  const adminConsole = isAdmin && !readerSurface;

  const accountRoleLabel = useMemo(() => {
    if (accountRole === 'admin') return '管理员';
    if (accountRole === 'user') return '读者';
    if (accountRole === 'guest') return '游客';
    return '—';
  }, [accountRole]);

  // 导航分组(与源栏编辑分层同语法);「关于」不入组,沉底在 spacer 之后。
  const navGroups = useMemo(() => [
    {
      label: '通用',
      items: [
        { id: 'account', label: '账户', icon: User },
        { id: 'appearance', label: '外观', icon: Palette },
        // 阅读偏好(issue #218):标题语言;游客也可用(只存本机),不挂锁。
        { id: 'reading', label: '阅读', icon: BookOpenText },
        { id: 'opml', label: '订阅源 OPML', icon: ArrowDownUp },
        // 反馈是「读者→管理员」的通道:admin 账号不向自己反馈,两个界面均不显。
        { id: 'feedback', label: '反馈与建议', icon: MessageSquare, show: !isAdmin },
      ],
    },
    {
      label: '接入集成',
      items: [
        { id: 'feed', label: '聚合接口', icon: Rss },
        { id: 'mcp', label: 'MCP 接入', icon: Plug2 },
        { id: 'skill', label: 'Agent 技能包', icon: Package },
      ],
    },
    {
      label: '管理',
      items: [
        // 管理组只在管理台界面出现;admin 在阅读器界面时设置柜与读者同观感。
        // 「数据同步」区已迁到 运维管理 → 节点同步(issue #261)。
        // 凭据整合台(v3.27 拍板 B):外部凭据单点编辑;消费页 chip 深链至此。
        { id: 'credentials', label: '凭据', icon: KeyRound, show: adminConsole },
      ],
    },
  ].map(group => ({ ...group, items: group.items.filter(item => item.show !== false) }))
    .filter(group => group.items.length > 0), [adminConsole, isAdmin]);

  const aboutItem = useMemo(() => ({ id: 'about', label: '关于', icon: Info }), []);
  const sections = useMemo(
    () => [...navGroups.flatMap(group => group.items), aboutItem],
    [navGroups, aboutItem],
  );

  const [active, setActive] = useState('account');
  // 本次设置柜打开期间由父组件唯一持有的明文 dfeed_ 令牌与轮换在途状态（同一会话一次仅允许一个轮换请求，跨分区切页保持在途锁）。
  const [sessionToken, setSessionToken] = useState(() => createEmptySessionTokenState(0, username));
  const openRef = useRef(open);
  const usernameRef = useRef(username);
  const showToastRef = useRef(showToast);
  const rotateGuardRef = useRef({ seq: 0, active: false, epoch: -1, username: '' });
  useEffect(() => { openRef.current = open; }, [open]);
  useEffect(() => { usernameRef.current = username; }, [username]);
  useEffect(() => { showToastRef.current = showToast; }, [showToast]);

  // 渲染期按当前 open 与 username 同步屏蔽上一会话/上一账号的缓存明文与轮换中状态，消除 useEffect 执行前的单次提交串号窗口。
  const visibleSessionToken = useMemo(
    () => projectVisibleSessionToken(sessionToken, { isOpen: Boolean(open), currentUsername: username }),
    [sessionToken, open, username],
  );
  const visibleSessionRef = useRef(visibleSessionToken);
  useEffect(() => { visibleSessionRef.current = visibleSessionToken; }, [visibleSessionToken]);

  // 打开时落到深链分区并刷新会话代次；关闭或切换账号时递增代次、清空明文并解除旧会话轮换锁。
  useEffect(() => {
    if (open) setActive(initialSection || 'account');
  }, [open, initialSection]);

  useEffect(() => {
    rotateGuardRef.current = {
      seq: rotateGuardRef.current.seq,
      active: false,
      epoch: -1,
      username: '',
    };
    setSessionToken((prev) => resetSessionTokenState(prev, username));
  }, [open, username]);

  const handleTokenIssued = useCallback((payload) => {
    setSessionToken((prev) =>
      applyIssuedSessionToken(prev, payload, {
        isOpen: Boolean(openRef.current),
        currentUsername: usernameRef.current,
      }),
    );
  }, []);

  const handleRotateFeedToken = useCallback(() => {
    if (!openRef.current) return Promise.resolve();
    const cur = visibleSessionRef.current;
    const reqUsername = String(usernameRef.current || '');
    if (!reqUsername || cur.username !== reqUsername || cur.rotating) {
      return Promise.resolve();
    }
    if (
      rotateGuardRef.current.active &&
      rotateGuardRef.current.epoch === cur.epoch &&
      rotateGuardRef.current.username === reqUsername
    ) {
      return Promise.resolve();
    }
    const reqEpoch = cur.epoch;
    const rotateId = (rotateGuardRef.current.seq || 0) + 1;
    rotateGuardRef.current = {
      seq: rotateId,
      active: true,
      epoch: reqEpoch,
      username: reqUsername,
    };
    setSessionToken((prev) =>
      beginSessionTokenRotation(prev, {
        rotateId,
        isOpen: Boolean(openRef.current),
        currentUsername: reqUsername,
      }),
    );
    const toastForOwner = (msg, tone) => {
      if (openRef.current && String(usernameRef.current || '') === reqUsername) {
        showToastRef.current?.(msg, tone);
      }
    };
    return runAction(() => rotateFeedToken(), {
      showToast: toastForOwner,
      success: '已生成 个人聚合令牌',
      onSuccess: (result) => {
        setSessionToken((prev) =>
          applyIssuedSessionToken(
            prev,
            {
              token: result.token,
              tokenPreview: result.token_preview,
              epoch: reqEpoch,
              rotateId,
              username: reqUsername,
            },
            {
              isOpen: Boolean(openRef.current),
              currentUsername: usernameRef.current,
            },
          ),
        );
      },
    }).finally(() => {
      if (rotateGuardRef.current.seq === rotateId) {
        rotateGuardRef.current.active = false;
      }
      setSessionToken((prev) =>
        finishSessionTokenRotation(prev, {
          epoch: reqEpoch,
          rotateId,
          username: reqUsername,
        }),
      );
    });
  }, []);

  const handleToggleTokenReveal = useCallback(() => {
    setSessionToken((prev) => setSessionTokenRevealed(prev, !prev.revealed));
  }, []);

  const handleServerTokenStatus = useCallback((serverStatus, reqMeta) => {
    setSessionToken((prev) =>
      reconcileSessionTokenWithServer(prev, serverStatus, {
        ...(reqMeta || {}),
        currentUsername: usernameRef.current,
      }),
    );
  }, []);

  // 打开反馈分区即视为已读:上报 mark-seen(fire-and-forget)+ 通知 App 清角标。
  useEffect(() => {
    if (open && !isGuest && active === 'feedback' && feedbackUnread > 0) {
      markFeedbackSeen();
      onFeedbackSeen?.();
    }
  }, [open, isGuest, active, feedbackUnread, onFeedbackSeen]);

  const activeSection = sections.find(s => s.id === active) || sections[0];
  const guestLocked = (id) => isGuest && Boolean(GUEST_LOCKED_SECTIONS[id]);

  const navButton = (section) => (
    <button
      key={section.id}
      type="button"
      onClick={() => setActive(section.id)}
      className={`sett-nav-btn ${activeSection.id === section.id ? 'is-on' : ''}`}
    >
      <section.icon /> {section.label}
      {/* 反馈未读回复角标:数字胶囊贴行尾(读者账号才有反馈入口) */}
      {section.id === 'feedback' && feedbackUnread > 0 && (
        <span className="sett-nav-badge">{feedbackUnread > 99 ? '99+' : feedbackUnread}</span>
      )}
      {guestLocked(section.id) && <Lock className="guest-lock" aria-label="需要登录" />}
    </button>
  );

  return (
    <Modal open={open} onClose={onClose} closeOnOverlay size="none" panelClassName="sett-cab" ariaLabel="设置">
        <nav className="sett-nav" aria-label="设置分区">
          <div className="sett-nav-title">设置</div>
          {navGroups.map(group => (
            <div key={group.label} className="sett-nav-sec">
              <div className="sett-nav-group">{group.label}</div>
              {group.items.map(navButton)}
            </div>
          ))}
          <div className="sett-nav-spacer" />
          {navButton(aboutItem)}
        </nav>

        <div className="sett-body">
          <div className="sett-head">
            <span className="sett-head-title">{activeSection.label}</span>
            <button onClick={onClose} className="icon-button ml-auto h-8 w-8" aria-label="关闭设置">
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="sett-scroll">
            {isGuest && activeSection.id === 'account' && <GuestAccountSection onLogin={onGuestLogin} />}
            {guestLocked(activeSection.id) && <GuestGate sectionId={activeSection.id} onLogin={onGuestLogin} />}
            {!isGuest && activeSection.id === 'account' && (
              <AccountSection
                username={username}
                avatar={avatar}
                accountRoleLabel={accountRoleLabel}
                isAdmin={isAdmin}
                defaultSurface={runtimeInfo?.default_surface}
                passwordLoginEnabled={runtimeInfo?.password_login_enabled !== false}
                onUserUpdated={onUserUpdated}
                onLogout={onLogout}
                showToast={showToast}
              />
            )}
            {activeSection.id === 'appearance' && (
              <AppearanceSection theme={theme} onThemeChange={onThemeChange} />
            )}
            {activeSection.id === 'reading' && <ReadingSection desktop />}
            {activeSection.id === 'opml' && !isGuest && (
              <OpmlSection showToast={showToast} />
            )}
            {activeSection.id === 'feed' && !isGuest && (
              <FeedTokenSection
                showToast={showToast}
                adminScope={isAdmin}
                username={username}
                sessionToken={visibleSessionToken}
                onRotateToken={handleRotateFeedToken}
                onTokenIssued={handleTokenIssued}
                onToggleReveal={handleToggleTokenReveal}
                onServerTokenStatus={handleServerTokenStatus}
                onOpenMcp={() => setActive('mcp')}
              />
            )}
            {activeSection.id === 'mcp' && !isGuest && (
              <McpAccessSection
                showToast={showToast}
                canManage={adminConsole && collectorEnabled}
                adminScope={isAdmin}
                sessionToken={visibleSessionToken}
                onOpenFeed={() => setActive('feed')}
              />
            )}
            {activeSection.id === 'skill' && !isGuest && (
              <SkillSection showToast={showToast} />
            )}
            {activeSection.id === 'credentials' && adminConsole && (
              <CredentialsSection showToast={showToast} onOpenAdminPodcast={onOpenAdminPodcast} onOpenAdminSync={onOpenAdminSync} onOpenAdminXQuota={onOpenAdminXQuota} />
            )}
            {activeSection.id === 'feedback' && !isGuest && (
              <FeedbackSection showToast={showToast} />
            )}
            {activeSection.id === 'about' && (
              <AboutSection accountRoleLabel={accountRoleLabel} isAdmin={adminConsole} version={runtimeInfo?.version} build={runtimeInfo?.build} />
            )}
          </div>
        </div>
    </Modal>
  );
}
