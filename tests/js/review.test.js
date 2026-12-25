"use strict";
const { test } = require('node:test');
const assert = require('node:assert/strict');
const {
  rvCostValues,
  rvDirectories,
  parsePrSections,
  parsePrRequirements,
  parseVerificationItems,
  parseVerificationRows,
  outcomeCounts,
  scoreTone,
  reviewScores,
  resolveEvidence,
  resolveOutcomes,
  outcomeStatus,
  outcomeHint,
  impactHint,
  staleBanner,
  requirementView,
  versionView,
  changesetState,
  revisionItems,
  verdictLabel,
  severityLabel,
} = require('../../src/app/static/review.js');

const record = {
  title: '分页',
  outcomes: [
    { name: '第二页可翻', expected: '看到第二页', actual: 'pytest 通过', status: 'pass', evidence: ['ev-1'] },
    { name: '空页', expected: '空列表', actual: '报错', status: 'fail', evidence: ['ev-2', 'ev-missing'] },
    { name: '旧记录没有状态', expected: '', actual: '', status: 'bogus', evidence: [] },
  ],
  impact: [
    { name: '列表页', paths: ['src/list.py'], scope: 'related', note: '主改动' },
    { name: '样式', paths: ['src/list.css'], scope: 'extra', note: '顺手改' },
    { name: '脚本', paths: [], scope: 'unknown', note: '' },
  ],
  evidence: [
    { id: 'ev-1', kind: 'command', label: 'pytest', outcome: 'passed', detail: '4 passed' },
    { id: 'ev-2', kind: 'file', label: 'src/list.py', outcome: 'failed', detail: '' },
  ],
};

test('outcomes normalize unknown statuses and resolve evidence ids against the record', () => {
  const rows = resolveOutcomes(record);
  assert.deepEqual(rows.map(row => row.status), ['pass', 'fail', 'unknown']);
  assert.deepEqual(rows.map(row => row.label), ['通过', '不符合', '未验证']);
  assert.equal(rows[0].evidence[0].found, true);
  assert.equal(rows[0].evidence[0].label, 'pytest');
  assert.equal(rows[0].evidence[0].outcome, 'passed');
  assert.deepEqual(rows[1].evidence.map(ref => [ref.id, ref.found]), [['ev-2', true], ['ev-missing', false]]);
  assert.equal(outcomeStatus('pass'), 'pass');
  assert.equal(outcomeStatus(undefined), 'unknown');
});

test('outcome and impact hints summarize counts, including extra scope', () => {
  assert.equal(outcomeHint(record.outcomes), '3 项 · 1 通过 · 1 不符合 · 1 未验证');
  assert.equal(outcomeHint([]), '未记录');
  assert.equal(impactHint(record.impact), '3 处 · 1 处需求外');
  assert.equal(impactHint(undefined), '未记录');
});

test('evidence with no ids is missing and review verdict or severity falls back safely', () => {
  assert.deepEqual(resolveEvidence(['x'], []), [{ id: 'x', found: false }]);
  assert.equal(verdictLabel('accept'), '接受');
  assert.equal(verdictLabel('revise'), '要求修改');
  assert.equal(verdictLabel('reject'), '拒绝');
  assert.equal(verdictLabel('approve'), '未定');
  assert.equal(severityLabel('high'), '高');
  assert.equal(severityLabel('critical'), '未分级');
});

test('stale banners only show for stale records and errors beat missing records', () => {
  assert.equal(staleBanner({ stale: false }), '');
  assert.match(staleBanner({ stale: true }), /已过期/);
  assert.deepEqual(changesetState({ changeset: { stale: true } }), { kind: 'ready', stale: true });
  assert.deepEqual(changesetState({ changeset: null }), { kind: 'empty' });
  assert.deepEqual(changesetState({ error: '无法读取 Git 事实' }), { kind: 'error', message: '无法读取 Git 事实' });
  assert.equal(changesetState(null).kind, 'error');
});

test('requirement prefers the restated goal and falls back to the original text', () => {
  assert.deepEqual(requirementView({ requirement: { text: '给列表加分页', source: 'e1' } }, { goal: '让列表可以按页查看' }), {
    text: '让列表可以按页查看', goal: '让列表可以按页查看', raw: '给列表加分页', source: 'e1', recorded: true,
  });
  assert.deepEqual(requirementView({ requirement: { text: '给列表加分页', source: 'e1' } }), {
    text: '给列表加分页', goal: '', raw: '给列表加分页', source: 'e1', recorded: true,
  });
  assert.deepEqual(requirementView({ requirement: { text: '  ', source: 'e1' } }), {
    text: '未记录需求', goal: '', raw: '', source: '', recorded: false,
  });
  assert.deepEqual(requirementView({}), { text: '未记录需求', goal: '', raw: '', source: '', recorded: false });
  assert.deepEqual(versionView({ version: { key: 'f7906eff5af28c09', branch: 'feat', base: 'HEAD' } }), {
    key: 'f7906eff', detail: 'feat · HEAD',
  });
  assert.deepEqual(versionView({ version: null }), { key: '', detail: '' });
});

test('revision items list failed and unknown outcomes, review findings, and extra-scope impact', () => {
  const review = {
    findings: [
      { severity: 'high', title: '缺少空页证据', detail: '', evidence: [] },
      { severity: 'critical', title: '越界写入', detail: '', evidence: [] },
    ],
  };
  assert.deepEqual(revisionItems(record, review), [
    '验收不符合：空页',
    '验收未验证：旧记录没有状态',
    '评审发现（高）：缺少空页证据',
    '评审发现（未分级）：越界写入',
    '需求外改动：样式',
  ]);
  assert.deepEqual(revisionItems(null, null), []);
});

test('cost bars only compare exact numbers with the same unit', () => {
  assert.deepEqual(rvCostValues({ baseline: '100 ms', current: '20.5ms' }), [100, 20.5]);
  assert.deepEqual(rvCostValues({ baseline: '0 条', current: '20 条' }), [0, 20]);
  assert.equal(rvCostValues({ baseline: '1 s', current: '200 ms' }), null);
  assert.equal(rvCostValues({ baseline: '未记录', current: '3 个失败' }), null);
  assert.equal(rvCostValues({ baseline: '约 12', current: '8' }), null);
});

test('directory totals rank by churn and separate missing counts from zero', () => {
  const files = [
    { path: 'root.md', added: 1, deleted: 0 },
    { path: 'src/web/a.js', added: 2, deleted: 3 },
    { path: 'src/web/b.js', added: 0, deleted: 2 },
    { path: 'src/web/icon.png', added: null, deleted: null },
  ];
  assert.deepEqual(rvDirectories(files), [
    { dir: 'src/web/', files: files.slice(1), added: 2, deleted: 5, missing: 1 },
    { dir: './', files: files.slice(0, 1), added: 1, deleted: 0, missing: 0 },
  ]);
});

test('PR body sections split by level two headings and fall back to one text block', () => {
  assert.deepEqual(parsePrSections('## Why\n目标\n\n## What changed\n- 改 A\n'), [
    { title: 'Why', text: '目标' },
    { title: 'What changed', text: '- 改 A' },
  ]);
  assert.deepEqual(parsePrSections('没有标题的说明'), [{ title: 'PR 说明', text: '没有标题的说明' }]);
  assert.deepEqual(parsePrSections(''), []);
});

test('outcome counts group statuses for the pie chart', () => {
  assert.deepEqual(outcomeCounts(record.outcomes), { pass: 1, fail: 1, unknown: 1, total: 3 });
  assert.deepEqual(outcomeCounts([]), { pass: 0, fail: 0, unknown: 0, total: 0 });
});

test('verification lines with status tokens become pie rows', () => {
  const text = '- [pass] 分页\n- [passed] command: pytest\n- [failed] 导出\n- 普通说明';
  assert.deepEqual(parseVerificationItems(text), [
    { name: '分页', status: 'pass' },
    { name: 'command: pytest', status: 'pass' },
    { name: '导出', status: 'fail' },
  ]);
  assert.deepEqual(parseVerificationItems('测试未完成'), []);
});

test('multi-requirement PR bodies pair level three headings across sections', () => {
  const body = '## Why\n### 分页\n翻页困难\n### 导出\n需要导出\n' +
    '## What changed\n### 分页\n- 支持末页\n### 导出\n- 新增导出\n' +
    '## Verification\n### 分页\n- [pass] 末页\n';
  assert.deepEqual(parsePrRequirements(body), [
    { title: '分页', why: '翻页困难', changes: '- 支持末页', verification: '- [pass] 末页' },
    { title: '导出', why: '需要导出', changes: '- 新增导出', verification: '' },
  ]);
  assert.equal(parsePrRequirements('## Why\n翻页困难\n## What changed\n支持末页'), null);
});

test('verification rows fall back to bullet heuristics when tokens are absent', () => {
  assert.deepEqual(parseVerificationRows('- 65 passed'), [{ name: '65 passed', status: 'pass' }]);
  assert.deepEqual(parseVerificationRows('- 3 failed, 5 passed'), [{ name: '3 failed, 5 passed', status: 'fail' }]);
  assert.deepEqual(parseVerificationRows('- 测试未完成'), [{ name: '测试未完成', status: 'unknown' }]);
  assert.deepEqual(parseVerificationRows('只有一句说明'), [{ name: '只有一句说明', status: 'unknown' }]);
  assert.deepEqual(parseVerificationRows('- [pass] 分页'), [{ name: '分页', status: 'pass' }]);
});

test('review scores condense outcomes, scope, findings and verdict into one bar', () => {
  const rough = {
    outcomes: [
      { name: 'a', status: 'pass' },
      { name: 'b', status: 'fail' },
      { name: 'c', status: 'unknown' },
    ],
    impact: [{ scope: 'related' }, { scope: 'extra' }, { scope: 'unknown' }],
  };
  const roughReview = { verdict: 'revise', findings: [{ severity: 'high' }, { severity: 'critical' }] };
  const scored = reviewScores(rough, roughReview);
  assert.deepEqual(scored.dimensions.map(row => [row.label, row.share, row.score]), [
    ['验收', 20, 10], ['范围', 20, 7], ['风险', 20, 12], ['评审', 20, 11], ['就绪', 20, 7],
  ]);
  assert.equal(scored.dimensions.reduce((sum, row) => sum + row.score, 0), scored.overall);
  assert.equal(scored.label, '先修改再提');
  assert.equal(scored.overall, 47);
  assert.equal(scored.tone, 'warn');

  const clean = { outcomes: [{ status: 'pass' }], impact: [{ scope: 'related' }] };
  const cleanReview = { verdict: 'accept', findings: [{ severity: 'low' }] };
  const good = reviewScores(clean, cleanReview);
  assert.deepEqual(good.dimensions.map(row => row.score), [20, 20, 19, 20, 19]);
  assert.equal(good.label, '可提出 PR');
  assert.equal(good.overall, 98);
  assert.equal(good.tone, 'good');

  const full = reviewScores(clean, { verdict: 'accept', findings: [] });
  assert.deepEqual(full.dimensions.map(row => row.score), [20, 20, 20, 20, 20]);
  assert.equal(full.overall, 100);
  assert.equal(full.label, '可提出 PR');

  const stale = reviewScores({ ...clean, stale: true }, cleanReview);
  assert.equal(stale.label, '需重新评审');
  assert.equal(stale.overall, 67);
  assert.equal(reviewScores(clean, null).label, '待评审');
  assert.equal(reviewScores(clean, { verdict: 'reject', findings: [] }).label, '不建议提出');
  assert.equal(scoreTone(80), 'good');
  assert.equal(scoreTone(60), 'warn');
  assert.equal(scoreTone(59), 'bad');
});
