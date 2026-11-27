// Run with: npm test (node --test, no extra dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  approvalReason,
  commandSegments,
  commandShape,
  formatCountdown,
  matchApprovals,
  remainingSeconds,
  suspiciousCharacters,
  verdictFromError,
  verdictMessage,
} from '../agentApproval.js';

test('plain commands stay one text segment', () => {
  assert.deepEqual(commandSegments('nmap -sV\tshop.acme.test\nid'), [{ type: 'text', text: 'nmap -sV\tshop.acme.test\nid' }]);
  assert.deepEqual(suspiciousCharacters('ls -la'), []);
});

test('invisible and look-alike characters are shown', () => {
  // zero-width space, a Cyrillic "а", a right-to-left override, a carriage return
  const cmd = 'curl​ https://аcme.test ‮; rm -rf /\r';
  const segs = commandSegments(cmd);
  assert.deepEqual(segs.filter((s) => s.type !== 'text'), [
    { type: 'invisible', code: 'U+200B' },
    { type: 'unusual', text: 'а', code: 'U+0430' },
    { type: 'invisible', code: 'U+202E' },
    { type: 'invisible', code: 'U+000D' },
  ]);
  assert.deepEqual(suspiciousCharacters(cmd), [
    { code: 'U+200B', invisible: true },
    { code: 'U+0430', invisible: false },
    { code: 'U+202E', invisible: true },
    { code: 'U+000D', invisible: true },
  ]);
  // Characters outside the BMP count once.
  assert.deepEqual(commandSegments('a\u{E0041}b'), [{ type: 'text', text: 'a' }, { type: 'invisible', code: 'U+E0041' }, { type: 'text', text: 'b' }]);
  // No-break space looks like a space but isn't one for bash.
  assert.equal(commandSegments('ls -la')[1].code, 'U+00A0');
});

test('commandShape flags long or multi-line commands', () => {
  assert.equal(commandShape('id'), null);
  assert.equal(commandShape('a\nb'), '2 lines · 3 characters — read it all before you approve');
  assert.ok(commandShape('x'.repeat(201)).startsWith('1 line · 201 characters'));
});

test('approvalReason says why the command waits', () => {
  assert.deepEqual(approvalReason({ matchedKeywords: ['sqlmap'], approvalMode: 'settings', executionMode: 'filter' }), { kind: 'keywords', keywords: ['sqlmap'] });
  assert.equal(approvalReason({ matchedKeywords: ['sqlmap'], approvalMode: 'ask_all' }).kind, 'ask_all');
  assert.equal(approvalReason({ matchedKeywords: [], executionMode: 'closed' }).kind, 'closed');
  assert.equal(approvalReason({}).kind, 'other');
});

test('remainingSeconds counts down from the request time (UTC)', () => {
  const now = Date.parse('2026-11-27T13:06:41Z');
  assert.equal(remainingSeconds('2026-11-27T13:05:41', 300, now), 240);
  assert.equal(remainingSeconds('2026-11-27T13:00:00', 30, now), 0);
  assert.equal(remainingSeconds(null, 300, now), null);
  assert.equal(remainingSeconds('2026-11-27T13:05:41', null, now), null);
  assert.equal(formatCountdown(245), '4:05');
  assert.equal(formatCountdown(9), '0:09');
});

test('verdicts say what was recorded', () => {
  assert.deepEqual(verdictMessage(true, { status: 'approved' }), { ok: true, text: 'Approved — relayed to the agent.' });
  assert.equal(verdictMessage(true, { status: 'executed' }).ok, true);
  assert.equal(verdictMessage(false, { status: 'rejected' }, 'out of scope').text, 'Denied — the agent gets your reason.');
  assert.equal(verdictMessage(false, { status: 'rejected' }, '  ').text, 'Denied — the agent skips it.');
  assert.equal(verdictMessage(true, { status: 'timeout' }).ok, false);
  assert.equal(verdictFromError('Command is already rejected').text, 'Already rejected — your decision was not recorded.');
  assert.ok(verdictFromError('Command is already timeout').text.startsWith('Too late'));
  assert.equal(verdictFromError('boom').text, 'boom');
});

test('matchApprovals puts each request under the call that asked for it', () => {
  const calls = [
    { toolUseId: 't1', command: 'sqlmap -u x', at: '2026-11-27T13:00:00Z', result: { text: 'done' } },
    { toolUseId: 't2', command: 'nmap y', at: '2026-11-27T13:01:00Z', result: null },
    { toolUseId: 't3', command: 'sqlmap -u x', at: '2026-11-27T13:02:00Z', result: null },
  ];
  const pending = [
    { id: 2, command: 'sqlmap -u x', created_at: '2026-11-27T13:02:01', status: 'pending' },
    { id: 1, command: 'sqlmap -u x ', created_at: '2026-11-27T13:00:01', status: 'executed' },
    { id: 3, command: 'whoami', created_at: '2026-11-27T13:03:00', status: 'pending' },
    // asked before any matching call (clock slack is 2 s): not this thread's
    { id: 4, command: 'nmap y', created_at: '2026-11-27T12:59:00', status: 'pending' },
  ];
  const { byTool, unmatched } = matchApprovals(calls, pending);
  assert.equal(byTool.get('t1').id, 1);
  assert.equal(byTool.get('t3').id, 2);
  assert.equal(byTool.has('t2'), false);
  assert.deepEqual(unmatched.map((p) => p.id).sort(), [3, 4]);
});

test('a waiting request keeps the open call over an older decided one', () => {
  const calls = [{ toolUseId: 't1', command: 'sqlmap -u x', at: '2026-11-27T13:00:00Z', result: null }];
  const pending = [
    { id: 1, command: 'sqlmap -u x', created_at: '2026-11-27T13:00:01', status: 'timeout' },
    { id: 2, command: 'sqlmap -u x', created_at: '2026-11-27T13:00:40', status: 'pending' },
  ];
  const { byTool, unmatched } = matchApprovals(calls, pending);
  assert.equal(byTool.get('t1').id, 2);
  assert.deepEqual(unmatched.map((p) => p.id), [1]);
});
