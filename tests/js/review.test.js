"use strict";
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { parseReview, reviewHistory, parsePrSections } = require('../../src/app/static/review.js');

const sample = {
  title: 'PR #128 用户分页', revision: 'abc1234',
  checks: [], steps: ['用户查询', '服务端截取'], risk: '取回了整张表',
  files: [{ path: 'users/query.py', reason: '分页查询', scope: 'related' }],
  pages: [{ page: 2, rows: ['021 陈明'], received: 21, evidence: '示例查询记录 Q1' }],
  changes: ['改用数据库分页'],
};

test('a report cannot claim success without evidence or use ambiguous page numbers', () => {
  const input = structuredClone(sample);
  input.checks.push({ name: 'next', expected: '21', actual: '21', status: 'pass', evidence: '' });
  assert.equal(parseReview(JSON.stringify(input)).checks[0].status, 'unknown');
  input.pages.push(input.pages[0]);
  assert.throws(() => parseReview(JSON.stringify(input)), /页码/);
});

test('pages are sorted by page number and must carry valid counts and evidence', () => {
  const input = structuredClone(sample);
  input.pages = [
    { page: 3, rows: ['041 王'], received: 1, evidence: 'Q2' },
    { page: 1, rows: ['001 陈'], received: 20, evidence: 'Q1' },
  ];
  assert.deepEqual(parseReview(JSON.stringify(input)).pages.map(p => p.page), [1, 3]);
  input.pages[0].received = -1;
  assert.throws(() => parseReview(JSON.stringify(input)), /分页记录/);
  input.pages[0].received = null;
  input.pages[0].evidence = '';
  assert.throws(() => parseReview(JSON.stringify(input)), /分页记录/);
});

test('PR body sections split by level two headings and fall back to one text block', () => {
  assert.deepEqual(parsePrSections('## Why\n目标\n\n## What changed\n- 改 A\n'), [
    { title: 'Why', text: '目标' },
    { title: 'What changed', text: '- 改 A' },
  ]);
  assert.deepEqual(parsePrSections('没有标题的说明'), [{ title: 'PR 说明', text: '没有标题的说明' }]);
  assert.deepEqual(parsePrSections(''), []);
});

test('review uses successful edits and latest completed response, never a pasted user block', () => {
  const text = '```tao-review\n{}\n```';
  const messages = [
    { role: 'user', text },
    { role: 'assistant', tool_calls: [
      {id:'a',arguments:{path:'./users/api'}}, {id:'b',arguments:{path:'orders/list'}},
      {id:'c',arguments:{command:'npm test'}}
    ] },
    { role:'tool', tool_call_id:'a', name:'edit' },
    { role:'tool', tool_call_id:'b', name:'write', is_error:true },
    { role:'tool', tool_call_id:'c', name:'bash', text:'failed', is_error:true },
  ];
  const review = reviewHistory(messages);
  assert.deepEqual([...review.writes], ['users/api']);
  assert.equal(review.runs[0].failed, true);
  assert.equal(review.report, undefined);
  messages.push({role:'assistant',text});
  assert.equal(reviewHistory(messages).report, '{}');
  messages.push({role:'user',text:'another task'});
  assert.equal(reviewHistory(messages).report, undefined);
});
