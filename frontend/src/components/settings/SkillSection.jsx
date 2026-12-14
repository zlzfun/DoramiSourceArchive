import { useState } from 'react';
import { Check, Copy, Download } from 'lucide-react';
import { API_BASE_URL } from '../../config';
import { copyText } from '../../utils/clipboard';
import { runAction } from '../../utils/runAction';
import {
  SKILL_TARGETS,
  buildSkillDownloadUrl,
  buildSkillInstallCommand,
} from '../../utils/mcpTools';

/**
 * Agent 技能包（设置柜·接入集成组）：支持桌面/编码 Agent（Claude Code / Codex / Cursor）的 ZIP 下载、
 * 目标 skills 目录复制及终端一行 mktemp 下载解压命令（按 API_BASE_URL 解析公开端点，适配同源与跨源部署）。
 */
export default function SkillSection({ showToast }) {
  const [targetKey, setTargetKey] = useState('claude');
  const [copiedKey, setCopiedKey] = useState('');

  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const activeTarget = SKILL_TARGETS.find((item) => item.key === targetKey) || SKILL_TARGETS[0];
  const downloadUrl = buildSkillDownloadUrl(API_BASE_URL, origin);
  const installCmd = buildSkillInstallCommand(API_BASE_URL, origin, activeTarget.key);

  const handleDownloadSkill = () => {
    const a = document.createElement('a');
    a.href = downloadUrl;
    a.download = 'dorami-daily-brief.zip';
    a.click();
  };

  const copy = (text, key, label) => runAction(() => copyText(text), {
    showToast,
    success: `已复制 ${label}`,
    error: '复制失败，请手动选择文本复制',
    onSuccess: () => { setCopiedKey(key); setTimeout(() => setCopiedKey(''), 1600); },
  });

  return (
    <div>
      <div className="sett-row">
        <span className="sett-id"><span className="sett-lbl">每日 AI 资讯技能</span></span>
        <span className="sett-ctl flex items-center gap-2">
          <span className="mini-seg" role="group" aria-label="目标 Agent">
            {SKILL_TARGETS.map((target) => {
              const isSelected = activeTarget.key === target.key;
              return (
                <button
                  key={target.key}
                  type="button"
                  aria-pressed={isSelected}
                  className={`mini-seg-btn ${isSelected ? 'is-on' : ''}`}
                  onClick={() => setTargetKey(target.key)}
                >
                  {target.label}
                </button>
              );
            })}
          </span>
          <button type="button" onClick={handleDownloadSkill} className="action-button action-button-secondary min-h-[32px] px-3 text-xs">
            <Download className="w-3.5 h-3.5" />
            下载技能包
          </button>
        </span>
      </div>

      <div className="endpoint mt-3">
        <span className="endpoint-method">解压到</span>
        <span className="endpoint-url" title={activeTarget.dir}>{activeTarget.dir}</span>
        <button type="button" className="copybtn" title="复制目录" onClick={() => copy(activeTarget.dir, `dir:${activeTarget.key}`, 'skills 目录')}>
          {copiedKey === `dir:${activeTarget.key}` ? <Check /> : <Copy />}
        </button>
      </div>

      <div className="codeblock">
        {installCmd}
        <button type="button" className="copybtn" title="复制安装命令" onClick={() => copy(installCmd, `cmd:${activeTarget.key}`, '终端安装命令')}>
          {copiedKey === `cmd:${activeTarget.key}` ? <Check /> : <Copy />}
        </button>
      </div>
    </div>
  );
}
