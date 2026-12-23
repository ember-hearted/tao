"use strict";
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { parseReview, reviewHistory, reviewExample } = require('../../src/app/static/review.js');

test('pagination preserves results but reduces returned rows on the last page', () => {
  const old = reviewExample(501, false).pages[0];
  const fixed = reviewExample(501, true).pages[0];
  assert.deepEqual(old.rows, fixed.rows);
  assert.deepEqual(old.rows.map(row => row.slice(0,5)), ['10001', '10002', '10003']);
  assert.equal(old.received, 10003);
  assert.equal(fixed.received, 3);
  assert.equal(reviewExample(2, false).pages[0].rows.length, 20);
});

test('a report cannot claim success without evidence or use ambiguous page numbers', () => {
  const input = reviewExample(2, false);
  input.checks.push({ name: 'next', expected: '21', actual: '21', status: 'pass', evidence: '' });
  assert.equal(parseReview(JSON.stringify(input)).checks[0].status, 'unknown');
  input.pages.push(input.pages[0]);
  assert.throws(() => parseReview(JSON.stringify(input)), /页码/);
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
