/**
 * The agent's state as the console shows it. The session states come from
 * GET /session (contract section 3.2); the console adds two of its own:
 * "unavailable" (the backend has no agent routes yet) and "none" (no session
 * yet). Pure: unit-tested in src/utils/__tests__/agentStatus.test.js.
 */

export const AGENT_STATES = {
  starting: { label: 'Starting', tone: 'sky', pulse: true },
  running: { label: 'Running', tone: 'green', pulse: true },
  waiting_approval: { label: 'Waiting for approval', tone: 'amber', pulse: true },
  budget_reached: { label: 'Budget reached', tone: 'red' },
  error: { label: 'Error', tone: 'red' },
  interrupted: { label: 'Interrupted', tone: 'gray' },
  held_by_terminal: { label: 'In the terminal', tone: 'violet' },
  idle: { label: 'Idle', tone: 'gray' },
  ended: { label: 'Stopped', tone: 'gray' },
  none: { label: 'Idle', tone: 'gray' },
  unavailable: { label: 'Not available yet', tone: 'gray' },
};

const ACTIVE = new Set(['starting', 'running', 'waiting_approval']);

/** The state to show: the session's, "waiting_approval" while one of its commands waits. */
export function effectiveAgentState({ statusAvailable, status, waitingApproval = false } = {}) {
  if (statusAvailable === false) return 'unavailable';
  const state = status?.session?.state;
  if (!state) return 'none';
  if (waitingApproval && (state === 'running' || state === 'starting')) return 'waiting_approval';
  return state;
}

export function agentStateInfo(state) {
  return AGENT_STATES[state] || { label: String(state || 'Unknown').replace(/_/g, ' '), tone: 'gray' };
}

/** The agent is doing something: Interrupt makes sense, Resume doesn't. */
export function isActiveState(state) {
  return ACTIVE.has(state);
}

/** A session in this state counts against Settings › AI's sessions at once. */
export function takesAPlace(state) {
  return ACTIVE.has(state) || state === 'held_by_terminal';
}

/**
 * One session's state as the panel shows it, from its entry in
 * status.sessions: "waiting_approval" while one of its commands waits.
 */
export function sessionState(session, { waitingApproval = false } = {}) {
  const state = session?.state;
  if (!state) return 'none';
  const waiting = waitingApproval || Number(session?.numbers?.waiting_approval) > 0;
  if (waiting && (state === 'running' || state === 'starting')) return 'waiting_approval';
  return state;
}

/**
 * The session to follow when none is chosen: one that waits for you, else
 * one that runs, else the latest (status.sessions is latest first).
 */
export function defaultSessionId(sessions) {
  const list = Array.isArray(sessions) ? sessions : [];
  const waiting = list.find((s) => sessionState(s) === 'waiting_approval');
  const running = list.find((s) => isActiveState(s.state));
  return (waiting || running || list[0])?.id || null;
}

/** A session process is there to stop. */
export function canStop(state) {
  return Boolean(state) && !['ended', 'none', 'unavailable'].includes(state);
}

/**
 * What the composer does in this state (see useAgentConsole send()):
 *   {mode: "message" | "start" | "resume" | null, reason?}
 * `viewing`: the session the thread shows, `current`: the status's session.
 */
export function composerMode({ state, viewingId, currentId, budget }) {
  if (state === 'unavailable') return { mode: null, reason: 'unavailable' };
  if (state === 'held_by_terminal') return { mode: null, reason: 'terminal' };
  const cap = Number(budget?.cap_usd);
  const spent = Number(budget?.spent_usd);
  if (state === 'budget_reached' || (Number.isFinite(cap) && cap > 0 && Number.isFinite(spent) && spent >= cap)) {
    return { mode: null, reason: 'budget' };
  }
  if (viewingId && currentId && viewingId !== currentId) {
    return isActiveState(state) ? { mode: null, reason: 'busy' } : { mode: 'resume', sessionId: viewingId };
  }
  if (state === 'none') return { mode: 'start' };
  if (state === 'ended' || state === 'error') return { mode: 'resume', sessionId: currentId };
  return { mode: 'message' };
}
