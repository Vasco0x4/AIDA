// Run with: npm test (node --test, no extra dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  buildThread,
  describeStateDetail,
  eventsOfPage,
  flattenCalls,
  formatDuration,
  isAddCardTool,
  isCommandTool,
  lastStateOf,
  latestSessionId,
  listSessions,
  mergeEvents,
  normalizeEvent,
  parseCardResult,
  parseServerDate,
  sessionOfEvents,
  sessionStats,
  toolResultText,
  toolSummary,
  truncateOutput,
} from '../agentEvents.js';

const fixture = (name) => JSON.parse(readFileSync(new URL(`../../components/agent/demo/${name}`, import.meta.url), 'utf8'));
const rows = (...names) => names.flatMap((n) => fixture(n)).map(normalizeEvent);

const EARLIER = '5c1f2b7e-3a94-4d0e-9a51-2f6c8e0b7d13';
const CURRENT = '9e4a7c21-6b38-4f15-8d2e-a07b3c5f9e64';

test('server dates without a zone are UTC', () => {
  assert.equal(parseServerDate('2026-11-27T13:02:00').toISOString(), '2026-11-27T13:02:00.000Z');
  assert.equal(parseServerDate('2026-11-27 13:02:00.123').toISOString(), '2026-11-27T13:02:00.123Z');
  assert.equal(parseServerDate('2026-11-27T14:02:00+01:00').toISOString(), '2026-11-27T13:02:00.000Z');
  assert.equal(parseServerDate(null), null);
  assert.equal(parseServerDate('nope'), null);
});

test('durations read like the mockup', () => {
  assert.equal(formatDuration(400), '0.4s');
  assert.equal(formatDuration(47000), '47s');
  assert.equal(formatDuration(125000), '2m 05s');
  assert.equal(formatDuration(3725000), '1h 02m');
  assert.equal(formatDuration(null), '');
});

test('normalizeEvent reads stored rows and wrapped relays, rejects junk', () => {
  const raw = fixture('run-until-approval.json')[0];
  const e = normalizeEvent(raw);
  assert.deepEqual(e, { id: 13, uuid: raw.event_uuid, sessionId: null, type: 'state', data: { state: 'starting' }, at: raw.created_at });
  assert.equal(normalizeEvent({ event: raw }).id, 13);
  assert.deepEqual(normalizeEvent({ ...raw, data: '{"state":"idle"}' }).data, { state: 'idle' });
  assert.equal(normalizeEvent({ type: 'state' }), null);
  assert.equal(normalizeEvent(null), null);
  assert.deepEqual(eventsOfPage({ events: [1] }), [1]);
  assert.deepEqual(eventsOfPage([2]), [2]);
  assert.deepEqual(eventsOfPage({}), []);
});

test('mergeEvents keeps id order and drops replayed duplicates', () => {
  const all = rows('earlier-session.json');
  const first = mergeEvents([], all.slice(0, 5));
  assert.equal(first.length, 5);
  const same = mergeEvents(first, all.slice(2, 4));
  assert.equal(same, first, 'nothing new → same array');
  const mixed = mergeEvents(first, [all[7], all[3], all[6], all[5]]);
  assert.deepEqual(mixed.map((e) => e.id), [1, 2, 3, 4, 5, 6, 7, 8]);
  const tail = mergeEvents(mixed, [all[8]]);
  assert.equal(tail.length, 9);
});

test('events before the SDK session id join the next session', () => {
  const events = rows('earlier-session.json', 'run-until-approval.json');
  const sids = sessionOfEvents(events);
  assert.equal(sids[0], EARLIER); // "starting", no session_id yet
  assert.equal(sids[1], EARLIER); // the prompt
  assert.equal(sids[12], CURRENT); // first event of the second run
  assert.equal(latestSessionId(events), CURRENT);
});

test('listSessions: titles, models, turns, end', () => {
  const sessions = listSessions(rows('earlier-session.json', 'run-until-approval.json', 'run-after-approve.json'));
  assert.equal(sessions.length, 2);
  const [earlier, current] = sessions;
  assert.equal(earlier.id, EARLIER);
  assert.equal(earlier.title, 'Check the TLS setup of shop.acme.test and tell me what is weak.');
  assert.equal(earlier.model, 'claude-haiku-5-5');
  assert.equal(earlier.turns, 3);
  assert.equal(earlier.ended, true);
  assert.equal(current.model, 'claude-sonnet-5-5');
  assert.equal(current.ended, false);
  assert.equal(current.lastState, 'idle');
  assert.ok(current.title.startsWith('Run a first web assessment'));
});

test('buildThread: the run until the approval', () => {
  const events = rows('earlier-session.json', 'run-until-approval.json');
  const items = buildThread(events, CURRENT);
  const kinds = items.map((i) => i.kind);
  assert.equal(kinds[0], 'user');
  assert.equal(kinds[1], 'session');
  assert.deepEqual(items[1].mcp, [{ name: 'aida-mcp', status: 'connected' }]);
  assert.equal(items.filter((i) => i.kind === 'thinking').length, 2);
  assert.equal(items.find((i) => i.kind === 'thinking').seconds, 7);

  const nmap = items.find((i) => i.toolUseId === 'toolu_nmap');
  assert.equal(nmap.status, 'ok');
  assert.equal(nmap.durationMs, 47000);
  assert.equal(nmap.command, 'nmap -sV -Pn --top-ports 1000 shop.acme.test');

  const task = items.find((i) => i.toolUseId === 'toolu_task');
  assert.equal(task.status, 'ok');
  assert.deepEqual(task.children.map((c) => c.kind), ['user', 'text', 'tool', 'tool', 'text']);
  assert.equal(task.children[2].toolUseId, 'toolu_ffuf');
  assert.equal(task.children[2].status, 'ok');
  assert.ok(!items.some((i) => i.toolUseId === 'toolu_ffuf'), 'sub-agent calls are nested, not top level');

  const card = items.find((i) => i.kind === 'card');
  assert.equal(card.cardId, 128);
  assert.equal(card.severity, 'HIGH');
  assert.equal(card.title, 'Exposed .git directory');
  assert.equal(card.status, 'ok');

  const sqlmap = items.find((i) => i.toolUseId === 'toolu_sqlmap');
  assert.equal(sqlmap.status, 'running');
  assert.equal(sqlmap.result, null);
  assert.equal(lastStateOf(events, CURRENT), 'waiting_approval');

  const calls = flattenCalls(items);
  assert.ok(calls.some((c) => c.toolUseId === 'toolu_ffuf'));
});

test('buildThread: after approval, the run ends with a result', () => {
  const items = buildThread(rows('run-until-approval.json', 'run-after-approve.json'), CURRENT);
  const sqlmap = items.find((i) => i.toolUseId === 'toolu_sqlmap');
  assert.equal(sqlmap.status, 'ok');
  assert.ok(sqlmap.result.text.includes('GET parameter \'category\' is vulnerable'));
  const cards = items.filter((i) => i.kind === 'card');
  assert.deepEqual(cards.map((c) => [c.cardId, c.severity]), [[128, 'HIGH'], [129, 'CRITICAL']]);
  const last = items[items.length - 1];
  assert.equal(last.kind, 'result');
  assert.equal(last.numTurns, 9);
  assert.equal(last.costUsd, 0.42);
});

test('buildThread: a deny shows as an error result, calls left open are closed', () => {
  const items = buildThread(rows('run-until-approval.json', 'run-after-deny.json'), CURRENT);
  assert.equal(items.find((i) => i.toolUseId === 'toolu_sqlmap').status, 'error');

  // An interrupted run: the call that never got its result stops spinning.
  const cut = rows('run-until-approval.json').slice(0, 7);
  cut.push(normalizeEvent({ id: 999, type: 'state', session_id: CURRENT, data: { state: 'interrupted' }, created_at: '2026-11-27T13:02:30Z' }));
  const cutItems = buildThread(cut, CURRENT);
  assert.equal(cutItems.find((i) => i.toolUseId === 'toolu_nmap').status, 'interrupted');
  assert.equal(cutItems[cutItems.length - 1].kind, 'state');
});

test('buildThread keeps unknown types out and orphans visible', () => {
  const items = buildThread([
    normalizeEvent({ id: 1, type: 'something.new', data: {}, created_at: null }),
    normalizeEvent({ id: 2, type: 'message.tool_result', data: { tool_use_id: 'toolu_x', is_error: false, content: 'ok' } }),
    normalizeEvent({ id: 3, type: 'message.assistant', data: { message_id: 'm', parent_tool_use_id: 'toolu_gone', blocks: [{ type: 'text', text: 'hi' }] } }),
  ]);
  assert.equal(items.length, 2);
  assert.equal(items[0].kind, 'tool');
  assert.equal(items[0].result.text, 'ok');
  assert.equal(items[1].orphanOf, 'toolu_gone');
});

test('sessionStats counts turns, commands and findings added', () => {
  const events = rows('earlier-session.json', 'run-until-approval.json', 'run-after-approve.json');
  assert.deepEqual(sessionStats(events, CURRENT), { turns: 9, commands: 7, findings: 2, cards: 2 });
  assert.deepEqual(sessionStats(events, EARLIER), { turns: 3, commands: 1, findings: 0, cards: 1 });
});

test('tool helpers', () => {
  assert.ok(isAddCardTool('mcp__aida-mcp__add_card'));
  assert.ok(isAddCardTool('mcp__aida__add_card'));
  assert.ok(!isAddCardTool('add_card'));
  assert.ok(isCommandTool('Bash'));
  assert.ok(isCommandTool('mcp__aida-mcp__execute'));
  assert.ok(!isCommandTool('Read'));
  assert.equal(toolSummary('Read', { file_path: '/workspace/x.txt' }), '/workspace/x.txt');
  assert.equal(toolSummary('Task', { description: 'Map the web content', prompt: 'p' }), 'Map the web content');
  assert.equal(toolSummary('TodoWrite', { todos: [{}, {}] }), '2 items');
  assert.equal(toolResultText([{ type: 'text', text: 'a' }, { type: 'image' }, 'b']), 'a\n[image]\nb');
  assert.equal(toolResultText(null), '');
  assert.deepEqual(parseCardResult('Finding added: X (CRITICAL — CVSS 9.3) [ID: 129]'), { cardId: 129, severity: 'CRITICAL' });
  assert.deepEqual(parseCardResult('No assessment loaded.'), { cardId: null, severity: null });
});

test('truncateOutput keeps the first lines', () => {
  const long = Array.from({ length: 100 }, (_, i) => `line ${i + 1}`).join('\n');
  const t = truncateOutput(long, { maxLines: 40 });
  assert.equal(t.truncated, true);
  assert.equal(t.hiddenLines, 60);
  assert.ok(t.text.endsWith('line 40'));
  assert.deepEqual(truncateOutput('short'), { text: 'short', hiddenLines: 0, truncated: false });
});

test('state details from aida-agentd are objects: shown as short text', () => {
  assert.equal(describeStateDetail(null), null);
  assert.equal(describeStateDetail('plain text'), 'plain text');
  assert.equal(describeStateDetail({ reason: 'terminal_released' }), 'taken back from the terminal');
  assert.equal(describeStateDetail({ code: 'cli_exited' }), 'Claude Code exited');
  assert.equal(describeStateDetail({ subtype: 'error_during_execution', api_error_status: 500 }),
    'error during execution · HTTP 500');
  assert.equal(describeStateDetail({ subtype: 'error_max_turns' }), 'max turns reached');
  assert.equal(describeStateDetail({ check_id: 'x', decision: 'allow' }), null);
  // A thread with an object detail renders text, not the object.
  const thread = buildThread([
    { id: 1, type: 'state', session_id: 's', data: { state: 'ended', detail: { reason: 'stopped' } }, created_at: '2026-11-28T10:00:00Z' },
  ].map(normalizeEvent));
  const row = JSON.stringify(thread);
  assert.ok(row.includes('stopped from the console'));
});
