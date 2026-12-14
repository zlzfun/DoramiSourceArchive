// 榜单(issue #221 收敛版):热点事件 · 深度阅读 · 播客精选的纯逻辑与结构护栏。
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  RANKING_SEGMENTS,
  beijingDayLabel,
  beijingStamp,
  beijingTime,
  eventKicker,
  eventMetaParts,
  eventMovement,
  eventStoryLinks,
  eventWindowHours,
  firstReportAt,
  latestUpdate,
  logoStack,
  memberTime,
  membersByTime,
  normalizeRankingSegment,
  rankingDataKey,
  rankingEmptyText,
  representativeOf,
  showRecentFlag,
  timelineDays,
} from '../src/utils/rankings.js';

const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8');

// 「现在」= 2026-11-02 11:00 北京时间(03:00Z)
const NOW = Date.parse('2026-11-02T03:00:00Z');

test('三段命名与顺序:热点事件 · 深度阅读 · 播客精选,默认热点事件', () => {
  assert.deepEqual(RANKING_SEGMENTS.map(([, label]) => label), ['热点事件', '深度阅读', '播客精选']);
  assert.equal(normalizeRankingSegment('nope'), 'events');
  assert.equal(normalizeRankingSegment('listens'), 'listens');
});

test('热点事件:本周 = 168 小时(默认),近 2 天 = 48 小时;两档各一份数据', () => {
  assert.equal(eventWindowHours('week'), 168);
  assert.equal(eventWindowHours(undefined), 168);
  assert.equal(eventWindowHours('recent'), 48);
  assert.equal(rankingDataKey('events', 'week'), 'events:week');
  assert.equal(rankingDataKey('events', 'recent'), 'events:recent');
  assert.equal(rankingDataKey('reads', 'recent'), 'reads');
});

test('空榜各一句话', () => {
  assert.equal(rankingEmptyText('events', 'week'), '近 7 天还没有被两家以上报道的事件');
  assert.equal(rankingEmptyText('events', 'recent'), '近 2 天还没有被两家以上报道的事件');
  assert.equal(rankingEmptyText('reads'), '近 7 天还没有达到门槛的深度内容');
  assert.equal(rankingEmptyText('listens'), '近 7 天还没有达到门槛的单集');
});

test('名次变化:对比快照 ↑ 绿 / ↓ 红 / 相等留空;没对比名次但有快照 = 进榜;没有快照留空', () => {
  assert.deepEqual(eventMovement({ rank: 2, previous_rank: 5 }, '2026-11-02'), { label: '↑3', direction: 'up', title: '较 11月2日 07:00 上升 3 位' });
  assert.deepEqual(eventMovement({ rank: 6, previous_rank: 1 }, '2026-11-02'), { label: '↓5', direction: 'down', title: '较 11月2日 07:00 下降 5 位' });
  assert.equal(eventMovement({ rank: 4, previous_rank: 4 }, '2026-11-02'), null);
  assert.deepEqual(eventMovement({ rank: 1, previous_rank: null }, '2026-11-02'), { label: '进榜', direction: 'enter', title: '11月2日 07:00 时不在榜上' });
  assert.equal(eventMovement({ rank: 1, previous_rank: null }, null), null);
  // 不画「新」签:is_new 不参与
  assert.equal(eventMovement({ rank: 1, previous_rank: 1, is_new: true }, '2026-11-02'), null);
});

test('「近 2 天」签只在本周视图、is_recent 为真时画', () => {
  assert.equal(showRecentFlag('week', { is_recent: true }), true);
  assert.equal(showRecentFlag('recent', { is_recent: true }), false);
  assert.equal(showRecentFlag('week', { is_recent: false, is_new: true }), false);
});

test('徽标叠放:至多 3 枚,超过时 2 枚 + 「+N」', () => {
  assert.deepEqual(logoStack(['a', 'b']), { shown: ['a', 'b'], rest: 0 });
  assert.deepEqual(logoStack(['a', 'b', 'c']), { shown: ['a', 'b', 'c'], rest: 0 });
  assert.deepEqual(logoStack(['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h']), { shown: ['a', 'b'], rest: 6 });
  assert.deepEqual(logoStack(null), { shown: [], rest: 0 });
});

const DETAIL = {
  event_id: 560,
  rank: 1,
  publisher_count: 3,
  member_count: 4,
  representative: { article_id: 'g1', title: 'Gemini 4 Carbon', source_id: 'gemini', source_name: 'Gemini 模型公告', source_role: 'official', url: 'https://x', publish_date: '2026-10-28T23:00:00Z' },
  publishers: [
    { key: 'google', name: 'Gemini 模型公告', count: 2, source_id: 'gemini' },
    { key: 'arena', name: 'Arena 排行榜更新', count: 1, source_id: 'arena' },
    { key: 'ls', name: 'Latent Space', count: 1, source_id: 'latent' },
  ],
  members: [
    { article_id: 'l1', title: '[AINews] Carbon tops', title_zh: 'Carbon 登顶', source_id: 'latent', source_name: 'Latent Space', source_role: 'personal', publisher_key: 'ls', report_at: '2026-11-01T17:30:00Z', is_representative: false, summary: '最新一篇' },
    { article_id: 'a1', title: 'Arena update', source_id: 'arena', source_name: 'Arena 排行榜更新', source_role: 'leaderboard', publisher_key: 'arena', report_at: '2026-10-30T02:00:00Z', is_representative: false },
    { article_id: 'd1', title: 'DeepMind 博客', source_id: 'deepmind', source_name: 'Google DeepMind 博客', source_role: 'official', publisher_key: 'google', report_at: '2026-10-29T01:00:00Z', is_representative: false },
    { article_id: 'g1', title: 'Gemini 4 Carbon', title_zh: 'Gemini 4 Carbon 发布', source_id: 'gemini', source_name: 'Gemini 模型公告', source_role: 'official', publisher_key: 'google', report_at: '2026-10-28T23:00:00Z', publish_date: '2026-10-28T23:00:00Z', is_representative: true, summary: '代表报道摘要' },
  ],
};

test('代表报道固定取成员里标记的那篇(带中文标题与摘要);首报 = 成员最早发布时间', () => {
  const rep = representativeOf(DETAIL);
  assert.equal(rep.article_id, 'g1');
  assert.equal(rep.title_zh, 'Gemini 4 Carbon 发布');
  assert.equal(rep.url, 'https://x');
  assert.equal(firstReportAt(DETAIL), '2026-10-28T23:00:00Z');
  assert.equal(firstReportAt({ ...DETAIL, first_report_at: '2026-10-27T00:00:00Z' }), '2026-10-27T00:00:00Z');
  assert.equal(representativeOf({ members: [] }), null);
});

test('成员时间:先读有效发布时间 published_at(晚入库的旧稿不按归组用的截断值排),旧响应退回 report_at / publish_date', () => {
  const late = { article_id: 'late', published_at: '2026-10-24T02:00:00Z', report_at: '2026-10-30T04:00:00Z' };
  const fresh = { article_id: 'fresh', published_at: '2026-10-28T02:00:00Z', report_at: '2026-10-29T00:00:00Z' };
  assert.equal(memberTime(late), '2026-10-24T02:00:00Z');
  assert.equal(memberTime({ report_at: 'r', publish_date: 'p' }), 'r');
  assert.equal(memberTime({ publish_date: 'p' }), 'p');
  assert.deepEqual(membersByTime({ members: [late, fresh] }).map((m) => m.article_id), ['fresh', 'late']);
  assert.equal(firstReportAt({ members: [fresh, late] }), '2026-10-24T02:00:00Z');
  assert.deepEqual(timelineDays([fresh, late], NOW).map((day) => day.items[0].article_id), ['fresh', 'late']);
});

test('最新进展:最新一篇不是代表报道时才有', () => {
  assert.equal(latestUpdate(DETAIL).article_id, 'l1');
  assert.equal(latestUpdate({ ...DETAIL, members: DETAIL.members.slice(3) }), null);
  // 乱序也按报道时间取最新
  assert.equal(membersByTime({ members: [...DETAIL.members].reverse() })[0].article_id, 'l1');
});

test('时间线按北京时间分日:今天 / 昨天 / M月D日 周X', () => {
  const days = timelineDays(membersByTime(DETAIL), NOW);
  assert.deepEqual(days.map((d) => [d.label, d.items.map((m) => m.article_id)]), [
    ['今天 · 11月2日', ['l1']],          // 11-01T17:30Z = 北京 11-02 01:30
    ['10月30日 周五', ['a1']],
    ['10月29日 周四', ['d1', 'g1']],       // 10-28T23:00Z = 北京 10-29 07:00
  ]);
  assert.equal(beijingDayLabel('2026-11-01T03:00:00Z', NOW), '昨天 · 11月1日');
  assert.equal(beijingTime('2026-11-01T17:30:00Z'), '01:30');
  assert.equal(beijingStamp('2026-10-31T09:32:46Z', NOW), '10月31日 17:32');
  assert.equal(beijingStamp('2025-12-31T09:32:46Z', NOW), '2025年12月31日 17:32');
});

test('没有真实时刻的报道(feed 只给日期,落 00:00)只画日期,不换算出「08:00」', () => {
  assert.equal(beijingTime('2026-10-28T00:00:00+00:00'), '');
  assert.equal(beijingStamp('2026-10-28T00:00:00+00:00', NOW), '10月28日');
  assert.equal(beijingDayLabel('2026-10-28T00:00:00+00:00', NOW), '10月28日 周三');
  assert.equal(beijingDayLabel('2026-11-02', NOW), '今天 · 11月2日');
  const days = timelineDays([{ article_id: 'x', report_at: '2026-10-28T00:00:00+00:00' }], NOW);
  assert.deepEqual(days.map((d) => d.key), ['2026-10-28']);
});

test('详情眉头按打开时所在视图与名次;不在榜上只写「热点事件」;元信息带首报', () => {
  assert.equal(eventKicker('week', 3), '热点事件 · 本周第 3 件');
  assert.equal(eventKicker('recent', 1), '热点事件 · 近 2 天第 1 件');
  assert.equal(eventKicker('week', null), '热点事件');
  assert.deepEqual(eventMetaParts(DETAIL, NOW), ['3 家报道', '4 篇', '首报 10月29日 07:00']);
});

test('榜单页结构:三段分段、无标签三轴 / 30 日趋势 / 全局高分榜 / 必读必听,不展示热度值', () => {
  const page = read('../src/components/RankingsPage.jsx');
  for (const gone of ['RANKING_AXES', '30 日趋势', '全局高分榜', '必读', '必听', 'fetchReaderRanking', 'hot_score', 'heat']) {
    assert.ok(!page.includes(gone), `不应再出现:${gone}`);
  }
  assert.match(page, /fetchReaderEvents\(/);
  assert.match(page, /fetchReaderEvent\(/);
  assert.match(page, /fetchReaderPicks\(/);
  // 详情:桌面在榜单页内原地换成事件页(2026-11-04 目检由右侧抽屉改来)、手机走层原语 Sheet
  assert.ok(!page.includes('<Drawer'), '桌面事件详情不再是抽屉');
  assert.match(page, /className="reader-page-wrap rk-wrap rk-event"/);   // issue #279 第二批:事件页用整幅页面的统一版框
  assert.match(page, /返回榜单/);
  assert.match(page, /<Sheet[\s\S]*?className="rk-sheet"/);
  // 详情正文:代表报道 → 最新进展(卡片)→ 时间线;「来源」节取消,「阅读全文」不用实心主按钮
  const rep = page.indexOf('aria-label="代表报道"');
  const latest = page.indexOf('aria-label="最新进展"');
  const timeline = page.indexOf('时间线 · {');
  assert.ok(rep > 0 && rep < latest && latest < timeline, '详情顺序应为 代表报道 → 最新进展 → 时间线');
  for (const gone of ['报道时间线', '来源 · {', 'action-button-primary', 'rk-card-k', 'rk-read', '阅读全文']) {
    assert.ok(!page.includes(gone), `详情不应再有:${gone}`);
  }
  // 三节同一种小节标题(左上,卡外);两张卡首行同一种写法(来源在左、时间在右)
  for (const name of ['代表报道', '最新进展']) {
    assert.match(page, new RegExp(`<h3 className="drawer-sec-title">${name}</h3>`));
  }
  assert.equal((page.match(/className="rk-card-head"/g) || []).length, 2);
  assert.equal((page.match(/className="rk-card-time"/g) || []).length, 2);
  // 代表报道整卡可点(命中钮给焦点与读屏名,点击由卡接住);卡底外链不冒泡,不会顺带打开站内原文
  const repStart = page.indexOf('className="rk-rep"');
  const repEnd = page.indexOf('{latest && latestCard && (');
  assert.ok(repStart > 0 && repEnd > repStart, '代表报道的截取边界应当存在');
  const repCard = page.slice(repStart, repEnd);
  assert.match(repCard, /<button type="button" className="rk-hit"/);
  assert.match(repCard, /onClick=\{\(event\) => event\.stopPropagation\(\)\}/);
  // 桌面事件页两栏:时间线第一条就是最新进展,不再另放一张卡、也不写「时间线 · N 篇」;手机壳两样都留着
  assert.match(page, /timelineHead = true, latestCard = true/);
  assert.match(page, /timelineHead=\{mobile\} latestCard=\{mobile\}/);
  // 点进站内原文带上「从哪来」,返回时由 restore 交回
  assert.match(page, /from: 'rankings', segment: seg/);
  assert.match(page, /from: 'rankings', segment: 'events'/);
  assert.match(page, /restore = null/);
  const api = read('../src/api.js');
  for (const gone of ['fetchReaderRankings', 'fetchReaderRankingTag', 'fetchReaderRankingHistory']) {
    assert.ok(!api.includes(gone), `api.js 不应再有 ${gone}`);
  }
  assert.match(api, /\/reader\/events\?/);
  assert.match(api, /\/reader\/rankings\/picks\?/);
});

test('标签榜的旧样式随读者面撤出一并删除', () => {
  const css = read('../src/index.css') + read('../src/mobile.css');
  for (const gone of ['.ranking-tag-row', '.ranking-trend', '.ranking-content-row', '.ranking-must', '.ranking-global', '.ranking-layout']) {
    assert.ok(!css.includes(gone), `样式表不应再有 ${gone}`);
  }
});

test('行可悬停:点击由 <li> 接住、内容不再整片关指针;播客分数的 title / 读屏名带评分依据', () => {
  const page = read('../src/components/RankingsPage.jsx');
  assert.match(page, /<li className=\{`rk-row[^`]*`\.trim\(\)\} data-row=\{rowKey\} onClick=\{onClick\}>/);
  assert.match(page, /querySelector\('\.rk-hit'\)\?\.focus\(/);
  assert.match(page, /<button type="button" className="rk-hit" aria-label=\{label\} \/>/);
  assert.match(page, /podcastReaderBasisText\(/);
  assert.match(page, /title=\{scoreNote\}/);
  const css = read('../src/index.css');
  assert.ok(!/\.rk-side \{[^}]*pointer-events: none/.test(css), '.rk-side 不应再整片关指针(挡住 title)');
});

test('事件详情统一时间线与单跳前序回溯:后续事件成员自动合入时间线、不再单设后续进展分区', () => {
  assert.deepEqual(eventStoryLinks(null), []);
  assert.deepEqual(eventStoryLinks({ event_id: 10, story: {} }), []);
  // 单跳与多跳均只保留单一「前序事件」直溯起初事件(origin 优先)
  assert.deepEqual(
    eventStoryLinks({
      event_id: 30,
      story: {
        origin_event_id: 10,
        origin_title: '起初发布',
        origin_first_report_at: '2026-10-10T01:00:00Z',
        follows_event_id: 20,
        follows_title: '中期降价',
        follows_first_report_at: '2026-10-20T01:00:00Z',
      },
    }, NOW),
    [{ kind: 'origin', label: '前序事件', event_id: 10, title: '起初发布', date: '10月10日' }],
  );
  assert.deepEqual(eventStoryLinks({ event_id: 10, story: { origin_event_id: 10, origin_title: '自身' } }, NOW), []);

  const withFollowups = {
    ...DETAIL,
    followups: [
      {
        event_id: 590,
        title: '后续深度实测',
        first_seen_at: '2026-11-02T01:00:00Z',
        first_report_at: '2026-11-02T01:00:00Z',
        publishers: [
          { key: 'simon', name: 'Simon Willison', count: 1, source_id: 'simon' },
          { key: 'google', name: 'Gemini 模型公告', count: 1, source_id: 'gemini' },
        ],
        members: [
          {
            article_id: 'f1',
            title: 'Followup Review',
            source_id: 'simon',
            source_name: 'Simon Willison',
            publisher_key: 'simon',
            published_at: '2026-11-02T01:00:00Z',
            report_at: '2026-11-02T01:00:00Z',
            is_representative: true,
          },
          {
            article_id: 'f2',
            title: 'Google Official Note',
            source_id: 'gemini',
            source_name: 'Gemini 模型公告',
            publisher_key: 'google',
            published_at: '2026-11-02T00:30:00Z',
            report_at: '2026-11-02T00:30:00Z',
            is_representative: false,
          },
        ],
      },
      {
        // R3-1:临时源(provisional)后续事件 publishers 为空数组,计入总篇数但不虚增独立报道家数
        event_id: 591,
        title: '临时源转述',
        first_seen_at: '2026-11-02T02:00:00Z',
        first_report_at: '2026-11-02T02:00:00Z',
        publishers: [],
        members: [
          {
            article_id: 'prov1',
            title: 'Provisional Push Post',
            source_id: 'prov-push',
            source_name: '临时推送源',
            publisher_key: 'prov-push',
            published_at: '2026-11-02T02:00:00Z',
            report_at: '2026-11-02T02:00:00Z',
            is_representative: true,
          },
        ],
      },
    ],
  };
  const unified = membersByTime(withFollowups);
  assert.equal(unified[0].article_id, 'prov1');
  assert.equal(unified[0].is_representative, false);
  assert.equal(unified[1].article_id, 'f1');
  assert.equal(unified[1].is_representative, false);
  assert.equal(unified.filter((m) => m.is_representative).length, 1);
  // google 跨事件去重、prov-push 不计独立主体 -> 4 家报道(google/arena/ls/simon)· 7 篇
  assert.deepEqual(eventMetaParts(withFollowups, NOW), ['4 家报道', '7 篇', '首报 10月29日 07:00']);

  // R1-6 & R1-7:手机 Sheet 头部返回早报控件、早报往期/滚动上下文恢复护栏、无「后续进展」独立分区
  const rankingsPage = read('../src/components/RankingsPage.jsx');
  assert.ok(!rankingsPage.includes('后续进展'), '事件详情不应单独拆出后续进展分区');
  assert.match(rankingsPage, /className="rk-shead-row"[\s\S]*?\{originBackLabel\}/);
  assert.match(rankingsPage, /const \[fromOrigin, setFromOrigin\] = useState/);

  const mobileReader = read('../src/components/mobile/MobileReader.jsx');
  assert.match(mobileReader, /onReturnOrigin=\{eventOriginReturn \? returnFromEventOrigin : null\}/);
  assert.match(mobileReader, /setBriefRestore\(\{\s*date: b\.date \|\| null,/);

  const personalBrief = read('../src/components/PersonalBriefPage.jsx');
  assert.match(personalBrief, /kind: 'brief',\s*date: selDate,\s*revision: edition\?\.revision \?\? null/);
});
