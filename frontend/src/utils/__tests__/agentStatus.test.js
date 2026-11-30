// Run with: npm test (node --test, no extra dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  agentStateInfo, canStop, composerMode, defaultSessionId, effectiveAgentState, isActiveState, sessionState, takesAPlace,
} from '../agentStatus.js';

const status = (state, extra = {}) => ({ session: { id: 's1', state, model: 'm', approval_mode: 'settings' }, ...extra });

test('effectiveAgentState: missing routes, no session, waiting approval', () => {
  assert.equal(effectiveAgentState({ statusAvailable: false, status: status('running') }), 'unavailable');
  assert.equal(effectiveAgentState({ statusAvailable: true, status: { session: null } }), 'none');
  assert.equal(effectiveAgentState({ statusAvailable: true, status: status('running'), waitingApproval: true }), 'waiting_approval');
  assert.equal(effectiveAgentState({ statusAvailable: true, status: status('idle'), waitingApproval: true }), 'idle');
  assert.equal(effectiveAgentState({ statusAvailable: true, status: status('budget_reached') }), 'budget_reached');
});

test('the mockup labels', () => {
  assert.equal(agentStateInfo('running').label, 'Running');
  assert.equal(agentStateInfo('waiting_approval').label, 'Waiting for approval');
  assert.equal(agentStateInfo('waiting_approval').tone, 'amber');
  assert.equal(agentStateInfo('budget_reached').tone, 'red');
  assert.equal(agentStateInfo('idle').tone, 'gray');
  assert.equal(agentStateInfo('something_new').label, 'something new');
});

test('which buttons make sense', () => {
  assert.ok(isActiveState('running'));
  assert.ok(isActiveState('waiting_approval'));
  assert.ok(!isActiveState('idle'));
  assert.ok(canStop('idle'));
  assert.ok(!canStop('ended'));
  assert.ok(!canStop('unavailable'));
});

test('composerMode follows the session state', () => {
  assert.deepEqual(composerMode({ state: 'none' }), { mode: 'start' });
  assert.deepEqual(composerMode({ state: 'running', viewingId: 's1', currentId: 's1' }), { mode: 'message' });
  assert.deepEqual(composerMode({ state: 'idle', viewingId: 's1', currentId: 's1' }), { mode: 'message' });
  assert.deepEqual(composerMode({ state: 'ended', viewingId: 's1', currentId: 's1' }), { mode: 'resume', sessionId: 's1' });
  // an earlier session: resume it, unless the current one is busy
  assert.deepEqual(composerMode({ state: 'idle', viewingId: 's0', currentId: 's1' }), { mode: 'resume', sessionId: 's0' });
  assert.deepEqual(composerMode({ state: 'running', viewingId: 's0', currentId: 's1' }), { mode: null, reason: 'busy' });
  assert.equal(composerMode({ state: 'held_by_terminal' }).reason, 'terminal');
  assert.equal(composerMode({ state: 'unavailable' }).reason, 'unavailable');
  assert.equal(composerMode({ state: 'idle', budget: { spent_usd: 5.01, cap_usd: 5 } }).reason, 'budget');
  assert.equal(composerMode({ state: 'budget_reached' }).reason, 'budget');
});

test('one session of several: its state, waiting included', () => {
  assert.equal(sessionState(null), 'none');
  assert.equal(sessionState({ state: 'running' }), 'running');
  assert.equal(sessionState({ state: 'running', numbers: { waiting_approval: 1 } }), 'waiting_approval');
  assert.equal(sessionState({ state: 'starting' }, { waitingApproval: true }), 'waiting_approval');
  assert.equal(sessionState({ state: 'idle', numbers: { waiting_approval: 2 } }), 'idle');
});

test('the sessions that take a place, and the one followed by default', () => {
  assert.equal(takesAPlace('running'), true);
  assert.equal(takesAPlace('held_by_terminal'), true);
  assert.equal(takesAPlace('idle'), false);
  assert.equal(takesAPlace('ended'), false);
  const latestFirst = [
    { id: 'new-idle', state: 'idle' },
    { id: 'busy', state: 'running' },
    { id: 'asks', state: 'running', numbers: { waiting_approval: 1 } },
    { id: 'old', state: 'ended' },
  ];
  assert.equal(defaultSessionId(latestFirst), 'asks');
  assert.equal(defaultSessionId(latestFirst.filter((x) => x.id !== 'asks')), 'busy');
  assert.equal(defaultSessionId([{ id: 'a', state: 'idle' }, { id: 'b', state: 'ended' }]), 'a');
  assert.equal(defaultSessionId([]), null);
  assert.equal(defaultSessionId(undefined), null);
});
