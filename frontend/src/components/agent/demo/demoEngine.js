/**
 * A simulated agent for the console, played from the recorded fixtures of
 * this folder (events of contract section 4.2, stored as rows like 4.3).
 * Dev builds only: /assessments/:id/agent?demo=1 opens the run paused on its
 * approval, ?demo=live streams it in, ?demo=done shows it finished.
 *
 * It answers the calls the API engine answers, and pushes what the backend
 * WebSocket would (agent_event rows, agent_status, pending command changes).
 * Nothing leaves the browser.
 */
import earlierRows from './earlier-session.json';
import untilApprovalRows from './run-until-approval.json';
import afterApproveRows from './run-after-approve.json';
import afterDenyRows from './run-after-deny.json';
import pendingFixture from './pending-command.json';

const CURRENT = '9e4a7c21-6b38-4f15-8d2e-a07b3c5f9e64';
const MODELS = ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'];

const iso = (ms) => new Date(ms).toISOString();
// pending_commands.created_at comes without a zone from the backend.
const naive = (ms) => iso(ms).replace('Z', '');
const timeOfRow = (row) => Date.parse(row.created_at);

/** Rows moved in time so that the last one lands at `lastAt` (ms). */
function shifted(rows, lastAt, assessmentId) {
  const delta = lastAt - timeOfRow(rows[rows.length - 1]);
  return rows.map((r) => ({ ...r, assessment_id: assessmentId, created_at: iso(timeOfRow(r) + delta) }));
}

let uuidCounter = 0;
const demoUuid = () => {
  uuidCounter += 1;
  return `de300000-0000-4000-8000-${String(Date.now() % 1e8).padStart(8, '0')}${String(uuidCounter).padStart(4, '0')}`;
};

export function createDemoEngine({ assessmentId, mode = 'paused' }) {
  const id = Number(assessmentId) || 1;
  const now = Date.now();
  let handlers = null;
  let timers = [];
  let rows = [];
  let nextId = 1;
  let pending = [];

  const status = {
    container: 'running',
    agentd: 'connected',
    session: { id: CURRENT, state: 'running', model: MODELS[0], approval_mode: 'settings', started_at: null },
    budget: { spent_usd: 0.27, cap_usd: 5, tokens: 151200, cap_tokens: 20000000 },
  };
  const container = { state: 'running', name: `aida-agent-${id}`, image: 'vasco0x4/aida-agent:latest', sandbox: '2', created_at: iso(now - 26 * 3600 * 1000) };
  const policy = {
    assessment_id: id, provider: 'anthropic', agent_model: MODELS[0], retest_model: MODELS[2], allowed_models: MODELS,
    budget_usd: 5, budget_tokens: 20000000, spent_usd: 0.27, calls: 41,
  };
  const commandSettings = { execution_mode: 'filter', filter_keywords: ['rm', 'sqlmap', 'hydra', 'drop', 'sudo'], timeout_seconds: 300, http_method_rules: {} };

  const later = (ms, fn) => {
    const t = setTimeout(() => {
      timers = timers.filter((x) => x !== t);
      fn();
    }, ms);
    timers.push(t);
  };
  const statusCopy = () => ({ ...status, session: status.session ? { ...status.session } : null, budget: { ...status.budget } });
  const pushStatus = () => handlers?.onStatus?.(statusCopy());
  const pushPending = () => handlers?.onPending?.(pending.map((p) => ({ ...p })));

  /** Record and push one event (like aida-agentd → backend → WebSocket). */
  const emit = (type, data, { sessionId = status.session?.id ?? CURRENT, at = Date.now() } = {}) => {
    const row = { id: nextId, event_uuid: demoUuid(), assessment_id: id, session_id: sessionId, type, data, created_at: iso(at) };
    nextId += 1;
    rows.push(row);
    handlers?.onEvents?.([row]);
    if (type === 'state') {
      if (status.session && status.session.id === sessionId) status.session.state = data.state;
      pushStatus();
    }
    return row;
  };

  /** Play recorded rows one by one, keeping their order, compressing the waits. */
  const play = (source, { speed = 18, minMs = 250, maxMs = 1800, transform = (r) => r, onDone } = {}) => {
    let delay = 0;
    source.forEach((r, i) => {
      const gap = i === 0 ? 400 : Math.min(maxMs, Math.max(minMs, (timeOfRow(r) - timeOfRow(source[i - 1])) / speed));
      delay += gap;
      later(delay, () => {
        const row = transform(r);
        emit(row.type, row.data, { sessionId: row.session_id ?? status.session?.id });
        if (row.type === 'result') status.budget.spent_usd = Math.max(status.budget.spent_usd, Number(row.data.total_cost_usd) || 0);
      });
    });
    if (onDone) later(delay + 50, onDone);
  };

  const openPending = (createdAt) => {
    pending = [{ ...pendingFixture, assessment_id: id, created_at: naive(createdAt), status: 'pending' }];
    pushPending();
    // The request times out like a real one: the agent is refused.
    later(Math.max(0, createdAt + pending[0].timeout_seconds * 1000 - Date.now()) + 500, () => {
      if (pending[0]?.status === 'pending') resolve(false, 'timeout', { status: 'timeout' });
    });
  };

  const resolve = (approve, reason, overrides = {}) => {
    const p = pending[0];
    if (!p || p.status !== 'pending') {
      const err = new Error('Command is already decided');
      err.response = { status: 400, data: { detail: `Command is already ${p?.status || 'gone'}` } };
      throw err;
    }
    Object.assign(p, {
      status: approve ? 'approved' : 'rejected',
      resolved_by: 'admin',
      resolved_at: naive(Date.now()),
      rejection_reason: approve ? null : reason || null,
      ...overrides,
    });
    pushPending();
    if (approve) {
      play(afterApproveRows);
    } else {
      const why = overrides.status === 'timeout' ? 'the request timed out.' : (reason || 'no reason given.');
      play(afterDenyRows, {
        transform: (r) => (r.type === 'message.tool_result' && typeof r.data.content === 'string'
          ? { ...r, data: { ...r.data, content: r.data.content.replace('<reason>', why) } }
          : r),
      });
    }
    return { ...p };
  };

  // ------------------------------------------------------------- initial state
  const earlier = shifted(earlierRows, now - 19 * 3600 * 1000, id);
  if (mode === 'done') {
    const run = shifted([...untilApprovalRows, ...afterApproveRows], now - 4 * 60 * 1000, id);
    rows = [...earlier, ...run];
    status.session.state = 'idle';
    status.budget.spent_usd = 0.42;
    policy.spent_usd = 0.45;
    const ask = run.find((r) => r.type === 'state' && r.data.state === 'waiting_approval');
    pending = [{ ...pendingFixture, assessment_id: id, created_at: naive(timeOfRow(ask)), status: 'approved', resolved_by: 'admin', resolved_at: naive(timeOfRow(ask) + 29000) }];
  } else if (mode === 'live') {
    rows = [...earlier];
    status.session = null;
  } else {
    const run = shifted(untilApprovalRows, now - 6000, id);
    rows = [...earlier, ...run];
    status.session.state = 'waiting_approval';
  }
  if (status.session) status.session.started_at = rows.find((r) => r.session_id === CURRENT)?.created_at || null;
  nextId = Math.max(...rows.map((r) => r.id), 0) + 1;

  return {
    kind: 'demo',

    async load() {
      if (mode === 'paused') openPending(now - 6000);
      if (mode === 'live') {
        // The run starts a moment after the page opens.
        later(600, () => {
          status.session = { id: CURRENT, state: 'starting', model: MODELS[0], approval_mode: 'settings', started_at: iso(Date.now()) };
          pushStatus();
          const ask = untilApprovalRows.findIndex((r) => r.type === 'state' && r.data.state === 'waiting_approval');
          play(untilApprovalRows.slice(0, ask + 1), { onDone: () => openPending(Date.now()) });
        });
      }
      return {
        status: statusCopy(),
        statusAvailable: true,
        container: { ...container },
        containerAvailable: true,
        policy: { ...policy },
        commandSettings: { ...commandSettings },
        pending: pending.map((p) => ({ ...p })),
        events: rows.map((r) => ({ ...r })),
      };
    },

    async resync() {
      return { status: statusCopy(), pending: pending.map((p) => ({ ...p })), events: [] };
    },

    async refreshStatus() {
      return { status: statusCopy(), statusAvailable: true };
    },

    async refreshPending() {
      return pending.map((p) => ({ ...p }));
    },

    async start({ prompt, model, approval_mode: approvalMode, resume, session_id: resumeId }) {
      const sid = resume && resumeId ? resumeId : (resume && status.session?.id) || crypto.randomUUID();
      status.session = { id: sid, state: 'starting', model: model || MODELS[0], approval_mode: approvalMode || 'settings', started_at: iso(Date.now()) };
      emit('state', { state: 'starting' }, { sessionId: sid });
      emit('message.user', { text: prompt }, { sessionId: sid });
      later(700, () => {
        emit('message.system', { subtype: 'init', data: { model: status.session.model, tools: ['Bash', 'Read', 'Task', 'mcp__aida-mcp__add_card'], mcp_servers: [{ name: 'aida-mcp', status: 'connected' }] } }, { sessionId: sid });
        emit('state', { state: 'running' }, { sessionId: sid });
      });
      later(1800, () => {
        emit('message.assistant', { message_id: `msg_demo_${Date.now()}`, model: status.session.model, blocks: [{ type: 'text', text: '(Demo) A real agent would start working on this now, in this assessment\'s container.' }] }, { sessionId: sid });
        emit('result', { session_id: sid, subtype: 'success', is_error: false, num_turns: 1, duration_ms: 1800, total_cost_usd: status.budget.spent_usd }, { sessionId: sid });
        emit('state', { state: 'idle' }, { sessionId: sid });
      });
      return statusCopy();
    },

    async message(text) {
      const sid = status.session?.id ?? CURRENT;
      const wasIdle = ['idle', 'interrupted', null, undefined].includes(status.session?.state);
      emit('message.user', { text }, { sessionId: sid });
      if (wasIdle) emit('state', { state: 'running' }, { sessionId: sid });
      later(1500, () => {
        emit('message.assistant', { message_id: `msg_demo_${Date.now()}`, model: status.session?.model, blocks: [{ type: 'text', text: '(Demo) Got it. A real agent reads your message at its next step.' }] }, { sessionId: sid });
        if (wasIdle) {
          emit('result', { session_id: sid, subtype: 'success', is_error: false, num_turns: 1, duration_ms: 1500, total_cost_usd: status.budget.spent_usd }, { sessionId: sid });
          emit('state', { state: 'idle' }, { sessionId: sid });
        }
      });
      return { ok: true };
    },

    async interrupt() {
      for (const t of timers) clearTimeout(t);
      timers = [];
      emit('state', { state: 'interrupted' });
      return statusCopy();
    },

    async stop() {
      for (const t of timers) clearTimeout(t);
      timers = [];
      emit('state', { state: 'ended' });
      return statusCopy();
    },

    async patch(body) {
      if (!status.session) return statusCopy();
      if (body.model) {
        if (!MODELS.includes(body.model)) {
          const err = new Error('invalid model');
          err.response = { status: 422, data: { detail: { code: 'invalid_model', message: 'This model is not allowed for this assessment.' } } };
          throw err;
        }
        status.session.model = body.model;
      }
      if (body.approval_mode) status.session.approval_mode = body.approval_mode;
      pushStatus();
      return statusCopy();
    },

    async releaseTerminal() {
      if (status.session) status.session.state = 'idle';
      pushStatus();
      return statusCopy();
    },

    async recreateContainer() {
      return { ...container, outdated: null, update_available: false, created: true };
    },

    async approve(pendingId) {
      if (pending[0]?.id !== pendingId) throw new Error('Unknown command');
      return resolve(true);
    },

    async reject(pendingId, reason) {
      if (pending[0]?.id !== pendingId) throw new Error('Unknown command');
      return resolve(false, reason);
    },

    connect(next) {
      handlers = next;
      return () => {
        handlers = null;
      };
    },

    dispose() {
      for (const t of timers) clearTimeout(t);
      timers = [];
      handlers = null;
    },
  };
}
