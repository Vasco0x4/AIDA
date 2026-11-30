/**
 * Agent console API, under /api/assessments/{id}/agent (backend ↔ aida-agentd
 * contract, section 3): the container routes (phase 1b) and the session
 * routes (phase 1c).
 *
 * An older backend doesn't have them: a 404 "Not Found" from FastAPI's router
 * means "not available yet" (isMissingRoute), not an error to show.
 */
import apiClient from './api';
import { eventsOfPage } from '../utils/agentEvents';

const base = (assessmentId) => `/assessments/${assessmentId}/agent`;

/** Status: {container, agentd, session: {id, state, model, approval_mode, started_at}, budget}. */
export async function getSession(assessmentId) {
  const res = await apiClient.get(`${base(assessmentId)}/session`);
  return res.data;
}

/**
 * Start a session (creates or starts the container if needed, waits up to
 * 60 s for aida-agentd). body: {prompt, model?, approval_mode?, budget_usd?,
 * resume?: true, session_id?} — session_id picks the session to resume.
 */
export async function startSession(assessmentId, body) {
  const res = await apiClient.post(`${base(assessmentId)}/session`, body, { timeout: 150000 });
  return res.data;
}

/** A message during the run, or a new turn when the session is idle. */
export async function sendSessionMessage(assessmentId, text) {
  const res = await apiClient.post(`${base(assessmentId)}/session/message`, { text });
  return res.data;
}

export async function interruptSession(assessmentId) {
  const res = await apiClient.post(`${base(assessmentId)}/session/interrupt`);
  return res.data;
}

/** body: {model?, approval_mode?} */
export async function updateSession(assessmentId, body) {
  const res = await apiClient.patch(`${base(assessmentId)}/session`, body);
  return res.data;
}

export async function stopSession(assessmentId) {
  const res = await apiClient.delete(`${base(assessmentId)}/session`);
  return res.data;
}

/** Take the session back from `aida run` (kills the terminal's tmux session). */
export async function releaseTerminal(assessmentId) {
  const res = await apiClient.delete(`${base(assessmentId)}/session/terminal`);
  return res.data;
}

// --- several sessions: /agent/sessions/{sid}/... ----------------------------------

const one = (assessmentId, sessionId) => `${base(assessmentId)}/sessions/${encodeURIComponent(sessionId)}`;

/** {sessions: [{id, title, kind, state, numbers, workers, ...}], active_sessions, max_sessions}. */
export async function listAgentSessions(assessmentId, { archived = false } = {}) {
  const res = await apiClient.get(`${base(assessmentId)}/sessions`, { params: archived ? { archived: true } : {} });
  return res.data;
}

/**
 * A new session next to the others. body: {prompt, title?, kind?: "pentest" |
 * "free", fork_from?: session id (start as a copy of its conversation),
 * model?, approval_mode?}. Answers the status, `session` being the new one.
 */
export async function createAgentSession(assessmentId, body) {
  const res = await apiClient.post(`${base(assessmentId)}/sessions`, body, { timeout: 150000 });
  return res.data;
}

/** A message to that session: during its run, or a new turn (it resumes when it has no process). */
export async function messageAgentSession(assessmentId, sessionId, text) {
  const res = await apiClient.post(`${one(assessmentId, sessionId)}/message`, { text }, { timeout: 150000 });
  return res.data;
}

export async function interruptAgentSession(assessmentId, sessionId) {
  const res = await apiClient.post(`${one(assessmentId, sessionId)}/interrupt`);
  return res.data;
}

/** body: {title?, model?, approval_mode?, archived?} */
export async function patchAgentSession(assessmentId, sessionId, body) {
  const res = await apiClient.patch(one(assessmentId, sessionId), body);
  return res.data;
}

export async function stopAgentSession(assessmentId, sessionId) {
  const res = await apiClient.delete(one(assessmentId, sessionId));
  return res.data;
}

/** Take that session back from `aida run --session`. */
export async function releaseAgentSessionTerminal(assessmentId, sessionId) {
  const res = await apiClient.delete(`${one(assessmentId, sessionId)}/terminal`);
  return res.data;
}

/** Stop one worker of the session: whatever it does next is refused, so it ends and reports. */
export async function stopAgentWorker(assessmentId, sessionId, agentId) {
  const res = await apiClient.post(`${one(assessmentId, sessionId)}/workers/${encodeURIComponent(agentId)}/stop`);
  return res.data;
}

/** One page of agent_events, in id order. */
export async function listEvents(assessmentId, { afterId = null, limit = 200 } = {}) {
  const params = { limit };
  if (afterId !== null && afterId !== undefined) params.after_id = afterId;
  const res = await apiClient.get(`${base(assessmentId)}/events`, { params });
  return res.data;
}

/**
 * Every event after `afterId`, page by page; `onPage(rows)` gets each page.
 * Returns the last id seen (or `afterId` when there was nothing new).
 */
export async function listAllEvents(assessmentId, { afterId = null, limit = 200, onPage, maxPages = 500 } = {}) {
  let cursor = afterId;
  for (let page = 0; page < maxPages; page += 1) {
    const body = await listEvents(assessmentId, { afterId: cursor, limit });
    const rows = eventsOfPage(body);
    if (rows.length && onPage) onPage(rows);
    if (rows.length === 0) break;
    const last = Number(rows[rows.length - 1].id);
    // A server that ignored after_id would send the same page forever.
    if (!Number.isFinite(last) || (cursor !== null && last <= cursor)) break;
    cursor = last;
    const explicit = body && !Array.isArray(body) && typeof body.has_more === 'boolean';
    if (explicit ? !body.has_more : rows.length < limit) break;
  }
  return cursor;
}

/** {state: "absent"|"stopped"|"running", name, image, sandbox, created_at, outdated, update_available}. */
export async function getContainer(assessmentId) {
  const res = await apiClient.get(`${base(assessmentId)}/container`);
  return res.data;
}

/**
 * Replace the container (aida-runner): for one made by the older `aida run`,
 * whose key was revoked, or for a newer agent image. The workspace and the
 * Claude volume are kept; tools installed in the container are lost.
 */
export async function recreateContainer(assessmentId) {
  const res = await apiClient.post(`${base(assessmentId)}/container`, null, {
    params: { recreate: true }, timeout: 150000,
  });
  return res.data;
}

/** The route isn't there (backend without the agent console yet). */
export function isMissingRoute(error) {
  const status = error?.response?.status;
  if (status === 404) {
    const detail = error.response.data?.detail;
    return detail === undefined || detail === 'Not Found';
  }
  return status === 405 || status === 501;
}

const KNOWN_ERRORS = {
  container_unavailable: 'The agent container could not start: the runner did not answer or refused it.',
  container_outdated: 'The agent container must be recreated first (Container › Recreate): it was made by an older AIDA or its key was revoked.',
  agentd_unreachable: 'The agent did not connect within 60 seconds. Check its container.',
  session_busy: 'This session is already running, or the terminal holds it.',
  budget_reached: 'The budget of this assessment is reached. Raise it in Settings › AI to go on.',
  invalid_model: 'This model is not allowed for this assessment.',
};
const CODE_BY_STATUS = { 402: 'budget_reached', 409: 'session_busy', 503: 'container_unavailable', 504: 'agentd_unreachable' };

/** The error code of a failed agent call (contract section 8), or null. */
export function agentErrorCode(error) {
  const data = error?.response?.data;
  const detail = data?.detail;
  const code = (detail && typeof detail === 'object' && !Array.isArray(detail) && (detail.code || detail.error))
    || data?.code
    || data?.error
    || (typeof detail === 'string' && KNOWN_ERRORS[detail] ? detail : null);
  return code || CODE_BY_STATUS[error?.response?.status] || null;
}

/** A failed agent call, in words. */
export function agentErrorMessage(error) {
  const code = agentErrorCode(error);
  if (code && KNOWN_ERRORS[code]) return KNOWN_ERRORS[code];
  const detail = error?.response?.data?.detail;
  if (detail && typeof detail === 'object' && !Array.isArray(detail) && detail.message) return String(detail.message);
  if (Array.isArray(detail) && detail[0]?.msg) return `Invalid request: ${detail[0].msg}`;
  if (typeof detail === 'string') return detail;
  if (!error?.response) return 'AIDA did not answer. Check that the backend is running.';
  return `Request failed (${error.response.status}).`;
}

export default {
  getSession,
  startSession,
  sendSessionMessage,
  interruptSession,
  updateSession,
  stopSession,
  releaseTerminal,
  listAgentSessions,
  createAgentSession,
  messageAgentSession,
  interruptAgentSession,
  patchAgentSession,
  stopAgentSession,
  releaseAgentSessionTerminal,
  stopAgentWorker,
  listEvents,
  listAllEvents,
  getContainer,
  recreateContainer,
  isMissingRoute,
  agentErrorCode,
  agentErrorMessage,
};
