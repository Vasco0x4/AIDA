/**
 * Agent console: turn the agent_events of an assessment into what the console
 * shows. The events follow the backend ↔ aida-agentd contract: types and data
 * of section 4.2, stored rows of section 4.3 ({id, event_uuid, assessment_id,
 * session_id, type, data, created_at}).
 *
 * Pure and dependency-free (no React, no Vite), so it runs under `node --test`
 * (src/utils/__tests__/agentEvents.test.js).
 */

// ---------------------------------------------------------------------------
// Time
// ---------------------------------------------------------------------------

const ZONE_RE = /(Z|[+-]\d\d:?\d\d)$/i;

/** Backend timestamps are UTC, often without a zone ("2026-11-27T14:02:00"). */
const DETAIL_REASONS = {
  stopped: 'stopped from the console',
  terminal_released: 'taken back from the terminal',
  agentd_restarted: 'the agent container restarted',
  replaced: 'a new session replaced it',
};
const DETAIL_CODES = {
  cli_exited: 'Claude Code exited',
  cli_start_failed: 'Claude Code could not start',
  agentd_unreachable: 'the agent did not answer',
};

/**
 * The `detail` of a state event as a short text. aida-agentd sends objects
 * ({reason}, {code}, {subtype, api_error_status}...); a string is kept as is.
 */
export function describeStateDetail(detail) {
  if (detail === null || detail === undefined || detail === '') return null;
  if (typeof detail === 'string') return detail;
  if (typeof detail !== 'object' || Array.isArray(detail)) return null;
  const parts = [];
  if (detail.reason) parts.push(DETAIL_REASONS[detail.reason] || String(detail.reason).replace(/_/g, ' '));
  if (detail.code) parts.push(DETAIL_CODES[detail.code] || String(detail.code).replace(/_/g, ' '));
  if (detail.subtype && detail.subtype !== 'success') {
    parts.push(detail.subtype === 'error_max_turns' ? 'max turns reached' : String(detail.subtype).replace(/_/g, ' '));
  }
  if (detail.api_error_status) parts.push(`HTTP ${detail.api_error_status}`);
  return parts.length ? parts.join(' · ') : null;
}

export function parseServerDate(value) {
  if (value === null || value === undefined || value === '') return null;
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  let s = String(value).trim().replace(' ', 'T');
  if (/^\d{4}-\d\d-\d\d$/.test(s)) s += 'T00:00:00';
  const d = new Date(ZONE_RE.test(s) ? s : `${s}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** Milliseconds since the epoch, or null. */
export function timeOf(value) {
  const d = parseServerDate(value);
  return d ? d.getTime() : null;
}

/** "0.4s", "12s", "2m 05s", "1h 02m". */
export function formatDuration(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms < 0) return '';
  if (ms < 10000) return `${(ms / 1000).toFixed(1)}s`;
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

function secondsBetween(from, to) {
  const a = timeOf(from);
  const b = timeOf(to);
  if (a === null || b === null || b < a) return null;
  return Math.max(1, Math.round((b - a) / 1000));
}

// ---------------------------------------------------------------------------
// Events
// ---------------------------------------------------------------------------

/**
 * One stored event, from GET /events or an `agent_event` WebSocket message,
 * as {id, uuid, sessionId, type, data, at}. Returns null for anything else.
 */
export function normalizeEvent(raw) {
  if (!raw || typeof raw !== 'object') return null;
  // Tolerate a relay that wraps the row ({event: {...}}).
  const row = raw.event && typeof raw.event === 'object' && raw.event.type ? raw.event : raw;
  const id = Number(row.id);
  if (!Number.isFinite(id) || typeof row.type !== 'string') return null;
  let data = row.data;
  if (typeof data === 'string') {
    try {
      data = JSON.parse(data);
    } catch {
      data = { text: data };
    }
  }
  return {
    id,
    uuid: row.event_uuid || row.uuid || null,
    sessionId: row.session_id || null,
    type: row.type,
    data: data && typeof data === 'object' ? data : {},
    at: row.created_at || row.ts || null,
  };
}

/** The rows of a GET /events page: a bare list, or {events|items: [...]}. */
export function eventsOfPage(body) {
  if (Array.isArray(body)) return body;
  if (body && Array.isArray(body.events)) return body.events;
  if (body && Array.isArray(body.items)) return body.items;
  return [];
}

/**
 * Add normalized events to a list sorted by id, without duplicates (a replay
 * after a reconnection sends events the console already has). Returns the
 * same array when nothing is new, so React can skip the render.
 */
export function mergeEvents(existing, incoming) {
  const fresh = (incoming || []).filter(Boolean);
  if (fresh.length === 0) return existing;
  const lastId = existing.length ? existing[existing.length - 1].id : -Infinity;
  let ascending = true;
  for (let i = 0; i < fresh.length; i += 1) {
    const prev = i === 0 ? lastId : fresh[i - 1].id;
    if (!(fresh[i].id > prev)) {
      ascending = false;
      break;
    }
  }
  if (ascending) return existing.concat(fresh);
  const byId = new Map(existing.map((e) => [e.id, e]));
  let changed = false;
  for (const e of fresh) {
    if (!byId.has(e.id)) {
      byId.set(e.id, e);
      changed = true;
    }
  }
  if (!changed) return existing;
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

/**
 * The session of each event. An event without session_id (sent before the
 * SDK announced it: the prompt, "starting") belongs to the next session that
 * shows up, or to the previous one at the end of the list.
 */
export function sessionOfEvents(events) {
  const out = new Array(events.length).fill(null);
  let waiting = [];
  let last = null;
  events.forEach((e, i) => {
    if (e.sessionId) {
      for (const j of waiting) out[j] = e.sessionId;
      waiting = [];
      last = e.sessionId;
      out[i] = e.sessionId;
    } else {
      waiting.push(i);
    }
  });
  for (const j of waiting) out[j] = last;
  return out;
}

function firstLine(text, max = 90) {
  const line = String(text || '').trim().split('\n')[0].trim();
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}

/**
 * The sessions found in the events, oldest first:
 * {id, startedAt, lastAt, title, model, turns, ended, lastState}.
 */
export function listSessions(events) {
  const sids = sessionOfEvents(events);
  const map = new Map();
  events.forEach((e, i) => {
    const sid = sids[i];
    if (!sid) return;
    let s = map.get(sid);
    if (!s) {
      s = { id: sid, startedAt: e.at, lastAt: e.at, title: '', model: null, turns: 0, ended: false, lastState: null, messageIds: new Set() };
      map.set(sid, s);
    }
    s.lastAt = e.at || s.lastAt;
    const d = e.data;
    if (e.type === 'message.user' && !s.title && !d.parent_tool_use_id && d.text) s.title = firstLine(d.text);
    if (e.type === 'message.system' && d.subtype === 'init' && d.data?.model) s.model = d.data.model;
    if (e.type === 'message.assistant' && !d.parent_tool_use_id) {
      if (d.model) s.model = s.model || d.model;
      s.messageIds.add(d.message_id || `event-${e.id}`);
    }
    if (e.type === 'state' && d.state) {
      s.lastState = d.state;
      s.ended = d.state === 'ended';
    }
  });
  return [...map.values()].map(({ messageIds, ...s }) => ({ ...s, turns: messageIds.size }));
}

/** The last session_id of the events (the one the console shows by default). */
export function latestSessionId(events) {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    if (events[i].sessionId) return events[i].sessionId;
  }
  return null;
}

/** The id of the last event, for GET /events?after_id=. */
export function lastEventId(events) {
  return events.length ? events[events.length - 1].id : null;
}

// ---------------------------------------------------------------------------
// Tools
// ---------------------------------------------------------------------------

function asRecord(x) {
  return x && typeof x === 'object' && !Array.isArray(x) ? x : null;
}

/** "mcp__aida-mcp__add_card" → {server: "aida-mcp", tool: "add_card"}. */
export function parseMcpName(name) {
  const m = /^mcp__(.+?)__(.+)$/.exec(name || '');
  return m ? { server: m[1], tool: m[2] } : null;
}

/** The AIDA tool name, with or without the MCP prefix. */
function aidaTool(name) {
  const mcp = parseMcpName(name);
  return mcp ? mcp.tool : name;
}

/** The call starts a sub-agent ("Task" in older Claude Code, "Agent" now). */
export function isSubagentTool(name) {
  return name === 'Task' || name === 'Agent';
}

/** A finding, observation or info recorded through the AIDA MCP. */
export function isAddCardTool(name) {
  return Boolean(parseMcpName(name)) && aidaTool(name) === 'add_card';
}

/** The call runs a shell command: Bash, or AIDA's execute(). */
export function isCommandTool(name) {
  return name === 'Bash' || (Boolean(parseMcpName(name)) && aidaTool(name) === 'execute');
}

/** Icon family of a tool, for the thread. */
export function toolKind(name) {
  if (name === 'Bash' || name === 'BashOutput' || name === 'KillShell') return 'bash';
  if (name === 'Read' || name === 'NotebookRead') return 'read';
  if (name === 'Write' || name === 'Edit' || name === 'MultiEdit' || name === 'NotebookEdit') return 'edit';
  if (name === 'Glob' || name === 'Grep' || name === 'WebSearch') return 'search';
  if (name === 'WebFetch') return 'web';
  if (isSubagentTool(name)) return 'task';
  if (name === 'TodoWrite') return 'todo';
  if (parseMcpName(name)) return isCommandTool(name) ? 'bash' : 'mcp';
  return 'other';
}

/** The tool's name as shown: "Bash", "Read", or the AIDA tool ("execute"). */
export function toolLabel(name) {
  const mcp = parseMcpName(name);
  if (mcp) return mcp.tool;
  return name || 'Tool';
}

/** The call's subject on one line: its command, file, URL or query. */
export function toolSummary(name, input) {
  const r = asRecord(input);
  if (!r) return typeof input === 'string' ? firstLine(input, 400) : '';
  if (name === 'TodoWrite' && Array.isArray(r.todos)) {
    return `${r.todos.length} item${r.todos.length === 1 ? '' : 's'}`;
  }
  for (const k of ['command', 'cmd', 'file_path', 'notebook_path', 'path', 'url', 'query', 'pattern', 'title', 'code']) {
    const v = r[k];
    if (typeof v === 'string' && v.trim()) return firstLine(v, 400);
  }
  if (isSubagentTool(name)) {
    const d = r.description ?? r.prompt ?? r.subagent_type;
    if (typeof d === 'string') return firstLine(d, 400);
  }
  try {
    return firstLine(JSON.stringify(r), 400);
  } catch {
    return '';
  }
}

/** What the agent said the call is for, when it said it ("Scan the top ports"). */
export function toolIntent(name, input) {
  if (isSubagentTool(name)) return null; // the description is the summary
  const d = asRecord(input)?.description;
  return typeof d === 'string' && d.trim() ? d.trim() : null;
}

/** The full input, readable: the command as typed, else pretty JSON. */
export function toolInputText(input) {
  const r = asRecord(input);
  if (r && typeof r.command === 'string') return r.command;
  if (typeof input === 'string') return input;
  try {
    return JSON.stringify(input, null, 2);
  } catch {
    return String(input);
  }
}

/** The command a command tool runs, trimmed (what a pending command holds). */
export function toolCommand(name, input) {
  if (!isCommandTool(name)) return null;
  const c = asRecord(input)?.command;
  return typeof c === 'string' ? c.trim() : null;
}

/** A tool_result's content as text: a string, or blocks [{type: "text", text}]. */
export function toolResultText(content) {
  if (content === null || content === undefined) return '';
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === 'string') return part;
        if (part?.type === 'text') return part.text || '';
        if (part?.type === 'image') return '[image]';
        return '';
      })
      .filter(Boolean)
      .join('\n');
  }
  if (typeof content === 'object' && typeof content.text === 'string') return content.text;
  try {
    return JSON.stringify(content, null, 2);
  } catch {
    return String(content);
  }
}

/** First lines of a long output: {text, hiddenLines, truncated}. */
export function truncateOutput(text, { maxLines = 40, maxChars = 6000 } = {}) {
  const all = String(text || '');
  const lines = all.split('\n');
  let shown = lines.slice(0, maxLines).join('\n');
  let truncated = lines.length > maxLines;
  if (shown.length > maxChars) {
    shown = shown.slice(0, maxChars);
    truncated = true;
  }
  const hiddenLines = truncated ? Math.max(0, lines.length - shown.split('\n').length) : 0;
  return { text: shown, hiddenLines, truncated };
}

const CARD_ID_RE = /\[ID:\s*(\d+)\]/;
const CARD_SEVERITY_RE = /\((CRITICAL|HIGH|MEDIUM|LOW|INFO)\b/;

/** What add_card answered: "Finding added: X (HIGH — CVSS 7.5) [ID: 12]". */
export function parseCardResult(text) {
  const s = String(text || '');
  const id = CARD_ID_RE.exec(s);
  const sev = CARD_SEVERITY_RE.exec(s);
  return { cardId: id ? Number(id[1]) : null, severity: sev ? sev[1] : null };
}

// ---------------------------------------------------------------------------
// Thread
// ---------------------------------------------------------------------------

// States that leave a line in the thread. The others (starting, running,
// idle, waiting_approval) only drive the status pill.
const NOTABLE_STATES = new Set(['interrupted', 'budget_reached', 'held_by_terminal', 'error', 'ended']);
// After these, a call still without result will not get one.
const CLOSING_STATES = new Set(['interrupted', 'budget_reached', 'held_by_terminal', 'error', 'ended', 'idle']);

function makeToolItem(block, e, parent) {
  const name = block.name || 'Tool';
  const input = block.input ?? {};
  const base = {
    key: `e${e.id}.${block.tool_use_id || name}`,
    at: e.at,
    toolUseId: block.tool_use_id || null,
    name,
    input,
    parentToolUseId: parent || null,
    result: null,
    status: 'running',
    durationMs: null,
    children: [],
  };
  if (isAddCardTool(name)) {
    const r = asRecord(input) || {};
    return {
      ...base,
      kind: 'card',
      cardType: r.card_type || 'finding',
      title: r.title || 'Untitled',
      target: r.target_service || '',
      severity: r.severity || null,
      cardId: null,
    };
  }
  return { ...base, kind: 'tool', command: toolCommand(name, input) };
}

/**
 * The thread of one session: a list of items, sub-agent items nested under
 * the call that started them (`children`, from parent_tool_use_id).
 *
 * Items: session · user · text · thinking · tool · card · result · state · error · system.
 * Pass `sessionId` undefined to keep every event.
 */
export function buildThread(events, sessionId) {
  const sids = sessionOfEvents(events);
  const items = [];
  const tools = new Map();
  const open = new Set();
  let prevAt = null;
  let lastNotable = null;

  const push = (item, parent) => {
    const host = parent ? tools.get(parent) : null;
    if (host) {
      host.children.push(item);
    } else {
      if (parent) item.orphanOf = parent;
      items.push(item);
    }
  };

  const closeOpen = (why) => {
    for (const t of open) {
      if (t.status === 'running') t.status = why;
    }
    open.clear();
  };

  events.forEach((e, i) => {
    if (sessionId !== undefined && sids[i] !== sessionId) return;
    const d = e.data || {};
    const parent = d.parent_tool_use_id || null;
    switch (e.type) {
      case 'message.user': {
        if (typeof d.text === 'string' && d.text.trim()) {
          push({ kind: 'user', key: `e${e.id}`, at: e.at, text: d.text, eventId: e.id, parentToolUseId: parent }, parent);
        }
        break;
      }
      case 'message.assistant': {
        (d.blocks || []).forEach((b, bi) => {
          const key = `e${e.id}.${bi}`;
          if (b.type === 'text' && typeof b.text === 'string' && b.text.trim()) {
            push({ kind: 'text', key, at: e.at, text: b.text, parentToolUseId: parent }, parent);
          } else if (b.type === 'thinking') {
            push({ kind: 'thinking', key, at: e.at, text: b.text || '', seconds: secondsBetween(prevAt, e.at), parentToolUseId: parent }, parent);
          } else if (b.type === 'tool_use') {
            const item = makeToolItem(b, e, parent);
            if (item.toolUseId) tools.set(item.toolUseId, item);
            open.add(item);
            push(item, parent);
          }
        });
        break;
      }
      case 'message.tool_result': {
        let item = tools.get(d.tool_use_id);
        if (!item) {
          // A result whose call the console never saw: keep it visible.
          item = makeToolItem({ tool_use_id: d.tool_use_id, name: 'Tool', input: {} }, e, parent);
          if (item.toolUseId) tools.set(item.toolUseId, item);
          push(item, parent);
        }
        const text = toolResultText(d.content);
        item.result = { at: e.at, isError: Boolean(d.is_error), text };
        item.status = d.is_error ? 'error' : 'ok';
        const t0 = timeOf(item.at);
        const t1 = timeOf(e.at);
        item.durationMs = t0 !== null && t1 !== null && t1 >= t0 ? t1 - t0 : null;
        if (item.kind === 'card') {
          const parsed = parseCardResult(text);
          item.cardId = parsed.cardId;
          item.severity = parsed.severity || item.severity;
          if (!d.is_error && parsed.cardId === null) item.status = 'error'; // e.g. "No assessment loaded"
        }
        open.delete(item);
        break;
      }
      case 'result': {
        closeOpen('stopped');
        push({
          kind: 'result',
          key: `e${e.id}`,
          at: e.at,
          subtype: d.subtype || null,
          isError: Boolean(d.is_error),
          numTurns: Number.isFinite(Number(d.num_turns)) ? Number(d.num_turns) : null,
          durationMs: Number.isFinite(Number(d.duration_ms)) ? Number(d.duration_ms) : null,
          costUsd: Number.isFinite(Number(d.total_cost_usd)) ? Number(d.total_cost_usd) : null,
        }, null);
        lastNotable = null;
        break;
      }
      case 'state': {
        if (CLOSING_STATES.has(d.state)) closeOpen(d.state === 'idle' ? 'stopped' : d.state);
        if (NOTABLE_STATES.has(d.state) && lastNotable !== d.state) {
          push({ kind: 'state', key: `e${e.id}`, at: e.at, state: d.state, detail: describeStateDetail(d.detail) }, null);
          lastNotable = d.state;
        } else if (d.state === 'running' || d.state === 'starting') {
          lastNotable = null;
        }
        break;
      }
      case 'error': {
        push({ kind: 'error', key: `e${e.id}`, at: e.at, code: d.code || null, message: d.message || '' }, parent);
        break;
      }
      case 'message.system': {
        if (d.subtype === 'init') {
          const info = d.data || {};
          const servers = Array.isArray(info.mcp_servers) ? info.mcp_servers : [];
          push({
            kind: 'session',
            key: `e${e.id}`,
            at: e.at,
            model: info.model || null,
            toolCount: Array.isArray(info.tools) ? info.tools.length : null,
            mcp: servers.map((s) => ({ name: s.name, status: s.status })),
          }, parent);
        } else if (d.subtype === 'compact_boundary') {
          push({ kind: 'system', key: `e${e.id}`, at: e.at, text: 'Context compacted: earlier turns were summarized.' }, parent);
        }
        break;
      }
      default:
        break; // a type this console doesn't know: skipped
    }
    prevAt = e.at || prevAt;
  });
  return items;
}

/** Every tool and card item of a thread, children included, in order. */
export function flattenCalls(items, out = []) {
  for (const it of items) {
    if (it.kind === 'tool' || it.kind === 'card') {
      out.push(it);
      if (it.children?.length) flattenCalls(it.children, out);
    }
  }
  return out;
}

/** Turns, commands and cards of one session. */
export function sessionStats(events, sessionId) {
  const sids = sessionOfEvents(events);
  const messageIds = new Set();
  const cards = new Map();
  let commands = 0;
  events.forEach((e, i) => {
    if (sessionId !== undefined && sids[i] !== sessionId) return;
    const d = e.data || {};
    if (e.type === 'message.assistant') {
      if (!d.parent_tool_use_id) messageIds.add(d.message_id || `event-${e.id}`);
      for (const b of d.blocks || []) {
        if (b.type !== 'tool_use') continue;
        if (isCommandTool(b.name)) commands += 1;
        if (isAddCardTool(b.name)) cards.set(b.tool_use_id, { type: asRecord(b.input)?.card_type || 'finding', added: false });
      }
    } else if (e.type === 'message.tool_result' && cards.has(d.tool_use_id) && !d.is_error) {
      if (parseCardResult(toolResultText(d.content)).cardId !== null) cards.get(d.tool_use_id).added = true;
    }
  });
  const added = [...cards.values()].filter((c) => c.added);
  return {
    turns: messageIds.size,
    commands,
    findings: added.filter((c) => c.type === 'finding').length,
    cards: added.length,
  };
}

const TASK_SUBTYPES = new Set(['task_started', 'task_progress', 'task_notification', 'task_updated']);
const ASYNC_MARKERS = ['async agent launched', 'working in the background'];

/**
 * A worker launch's result that says Claude Code runs it in the background
 * ("Async agent launched"): the launch returns at once, the worker goes on,
 * and its end comes as a task_notification.
 */
export function isAsyncLaunch(content) {
  const head = toolResultText(content).slice(0, 400).toLowerCase();
  return ASYNC_MARKERS.some((m) => head.includes(m));
}
const WORKER_END = { completed: 'completed', failed: 'failed', stopped: 'stopped', killed: 'stopped' };
const count = (v) => (Number.isFinite(Number(v)) && Number(v) >= 0 ? Number(v) : null);

function applyUsage(worker, usage) {
  const u = asRecord(usage);
  if (!u) return;
  if (count(u.total_tokens) !== null) worker.totalTokens = count(u.total_tokens);
  if (count(u.tool_uses) !== null) worker.toolUses = count(u.tool_uses);
  if (count(u.duration_ms) !== null) worker.durationMs = count(u.duration_ms);
}

/**
 * The workers of one session: the sub-agents its lead launched, one per
 * mission (a target, or an area such as the authentication flow), in launch
 * order. From the lead's Agent/Task calls and the task_* events aida-agentd
 * relays; each worker's commands and findings are its own calls
 * (parent_tool_use_id). A foreground worker can't outlive the lead's turn:
 * one still running at the turn's result was stopped.
 */
export function workersFromEvents(events, sessionId) {
  const sids = sessionOfEvents(events);
  const list = [];
  const byLaunch = new Map(); // the lead's Agent/Task tool_use_id -> worker
  const byTask = new Map(); // Claude Code's task id (= agent_id) -> worker
  const cards = new Map(); // a worker's add_card tool_use_id -> worker
  events.forEach((e, i) => {
    if (sessionId !== undefined && sids[i] !== sessionId) return;
    const d = e.data || {};
    if (e.type === 'message.assistant') {
      const parent = d.parent_tool_use_id || null;
      for (const b of d.blocks || []) {
        if (b.type !== 'tool_use') continue;
        if (!parent && isSubagentTool(b.name) && b.tool_use_id) {
          const input = asRecord(b.input) || {};
          const worker = {
            key: b.tool_use_id,
            toolUseId: b.tool_use_id,
            taskId: null,
            mission: input.description || input.subagent_type || 'Worker',
            status: 'running',
            activity: null,
            lastTool: null,
            totalTokens: 0,
            toolUses: 0,
            durationMs: null,
            summary: null,
            commands: 0,
            findings: 0,
            startedAt: e.at,
            endedAt: null,
          };
          byLaunch.set(b.tool_use_id, worker);
          list.push(worker);
        } else if (parent && byLaunch.has(parent)) {
          const worker = byLaunch.get(parent);
          if (isCommandTool(b.name)) worker.commands += 1;
          if (isAddCardTool(b.name) && b.tool_use_id) cards.set(b.tool_use_id, worker);
        }
      }
    } else if (e.type === 'message.tool_result') {
      const worker = byLaunch.get(d.tool_use_id);
      if (worker && worker.status === 'running') {
        if (!d.is_error && isAsyncLaunch(d.content)) {
          worker.background = true; // it goes on: its task_notification ends it
        } else {
          worker.status = d.is_error ? 'failed' : 'completed';
          worker.endedAt = e.at;
        }
      }
      const owner = cards.get(d.tool_use_id);
      if (owner && !d.is_error && parseCardResult(toolResultText(d.content)).cardId !== null) owner.findings += 1;
    } else if (e.type === 'message.system' && TASK_SUBTYPES.has(d.subtype)) {
      const t = asRecord(d.data) || {};
      const worker = (t.task_id && byTask.get(t.task_id)) || (t.tool_use_id && byLaunch.get(t.tool_use_id)) || null;
      if (!worker) return; // not a worker (a background shell...), or its launch isn't loaded
      if (t.task_id && !worker.taskId) {
        worker.taskId = t.task_id;
        byTask.set(t.task_id, worker);
      }
      if (d.subtype === 'task_started') {
        if (t.description) worker.mission = t.description;
      } else if (d.subtype === 'task_progress') {
        applyUsage(worker, t.usage);
        if (t.description) worker.activity = t.description;
        if (t.last_tool_name) worker.lastTool = t.last_tool_name;
      } else {
        const end = WORKER_END[t.status ?? asRecord(t.patch)?.status];
        if (end) {
          worker.status = end;
          worker.endedAt = worker.endedAt || e.at;
        }
        if (t.summary) worker.summary = t.summary;
        applyUsage(worker, t.usage);
      }
    } else if (e.type === 'result') {
      // A foreground worker can't outlive the lead's turn; a background one goes on.
      for (const worker of list) {
        if (worker.status === 'running' && !worker.background) {
          worker.status = 'stopped';
          worker.endedAt = e.at;
        }
      }
    } else if (e.type === 'state' && (d.state === 'ended' || d.state === 'error')) {
      // The session is over: whatever still ran stopped with it.
      for (const worker of list) {
        if (worker.status === 'running') {
          worker.status = 'stopped';
          worker.endedAt = e.at;
        }
      }
    }
  });
  return list;
}

/**
 * Workers from the events, completed with the backend's view of them
 * (GET .../agent/session `workers`): their cost and the commands waiting for
 * approval. A worker only the backend knows (events not loaded) is kept.
 */
export function mergeWorkers(fromEvents, fromStatus) {
  const status = Array.isArray(fromStatus) ? fromStatus : [];
  const used = new Set();
  const merged = fromEvents.map((w) => {
    const s = status.find((x) => (x.tool_use_id && x.tool_use_id === w.toolUseId) || (w.taskId && x.agent_id === w.taskId));
    if (!s) return w;
    used.add(s);
    return {
      ...w,
      taskId: w.taskId || s.agent_id,
      // A terminal status wins over "running", whichever side has it.
      status: w.status !== 'running' ? w.status : (s.status || w.status),
      totalTokens: Math.max(w.totalTokens, s.total_tokens || 0),
      toolUses: Math.max(w.toolUses, s.tool_uses || 0),
      durationMs: Math.max(w.durationMs || 0, s.duration_ms || 0) || null,
      summary: w.summary || s.summary || null,
      activity: w.activity || s.activity || null,
      commands: Math.max(w.commands, s.commands || 0),
      costUsd: s.cost_usd ?? null,
      waitingApproval: s.waiting_approval || 0,
      context: s.context || null,
    };
  });
  for (const s of status) {
    if (used.has(s)) continue;
    merged.push({
      key: s.tool_use_id || s.agent_id,
      toolUseId: s.tool_use_id || null,
      taskId: s.agent_id,
      mission: s.mission || 'Worker',
      status: s.status || 'running',
      activity: s.activity || null,
      lastTool: s.last_tool || null,
      totalTokens: s.total_tokens || 0,
      toolUses: s.tool_uses || 0,
      durationMs: s.duration_ms || null,
      summary: s.summary || null,
      commands: s.commands || 0,
      findings: 0,
      costUsd: s.cost_usd ?? null,
      waitingApproval: s.waiting_approval || 0,
      context: s.context || null,
      startedAt: s.started_at || null,
      endedAt: s.ended_at || null,
    });
  }
  return merged;
}

/**
 * What happened on the assessment's agents, newest first: sessions that
 * start or end, workers launched and done, findings recorded (by the lead
 * or by a worker), approvals asked. `titles`: session id -> its name.
 */
export function activityFromEvents(events, titles = {}, limit = 40) {
  const sids = sessionOfEvents(events);
  const out = [];
  const seen = new Set(); // sessions whose first message was seen
  const launches = new Map(); // a lead's Agent/Task tool_use_id -> mission
  const cardCalls = new Map(); // add_card tool_use_id -> {by, title, severity, type}
  const ended = new Set(); // launches whose end was shown
  const name = (sid) => titles[sid] || 'Session';
  events.forEach((e, i) => {
    const sid = sids[i];
    const d = e.data || {};
    const push = (kind, text, extra = {}) => out.push({ key: `${e.id}-${kind}-${out.length}`, at: e.at, sessionId: sid, kind, text, ...extra });
    if (e.type === 'message.user' && !d.parent_tool_use_id && sid && !seen.has(sid)) {
      seen.add(sid);
      push('session', `${name(sid)} started`);
    } else if (e.type === 'message.assistant') {
      const parent = d.parent_tool_use_id || null;
      for (const b of d.blocks || []) {
        if (b.type !== 'tool_use' || !b.tool_use_id) continue;
        const input = asRecord(b.input) || {};
        if (!parent && isSubagentTool(b.name)) {
          const mission = input.description || input.subagent_type || 'a worker';
          launches.set(b.tool_use_id, mission);
          push('launch', `Lead launched ${mission}`, { who: 'Lead' });
        } else if (isAddCardTool(b.name)) {
          cardCalls.set(b.tool_use_id, {
            by: parent && launches.has(parent) ? launches.get(parent) : 'Lead',
            title: input.title || 'a card',
            severity: input.severity || null,
            type: input.card_type || 'finding',
          });
        }
      }
    } else if (e.type === 'message.tool_result') {
      if (launches.has(d.tool_use_id)) {
        const mission = launches.get(d.tool_use_id);
        if (!d.is_error && isAsyncLaunch(d.content)) return; // goes on in the background
        if (ended.has(d.tool_use_id)) return;
        ended.add(d.tool_use_id);
        push(d.is_error ? 'worker-failed' : 'worker-done', `${mission} ${d.is_error ? 'failed' : 'finished'}`, { who: mission });
      } else if (cardCalls.has(d.tool_use_id) && !d.is_error) {
        const card = cardCalls.get(d.tool_use_id);
        if (parseCardResult(toolResultText(d.content)).cardId !== null) {
          const label = card.type === 'finding' ? 'a finding' : `an ${card.type}`;
          push('card', `${card.by} recorded ${label}: ${card.title}`, { who: card.by, severity: card.severity, cardType: card.type });
        }
      }
    } else if (e.type === 'message.system' && (d.subtype === 'task_notification' || d.subtype === 'task_updated')) {
      // A background worker's end.
      const t = asRecord(d.data) || {};
      const status = t.status ?? asRecord(t.patch)?.status;
      if (!t.tool_use_id || !launches.has(t.tool_use_id) || ended.has(t.tool_use_id) || !WORKER_END[status]) return;
      ended.add(t.tool_use_id);
      const mission = launches.get(t.tool_use_id);
      const failed = status === 'failed';
      push(failed ? 'worker-failed' : 'worker-done', `${mission} ${failed ? 'failed' : status === 'completed' ? 'finished' : 'stopped'}`, { who: mission });
    } else if (e.type === 'state' && sid) {
      if (d.state === 'waiting_approval' && d.detail?.command) {
        push('approval', `${name(sid)} asks to run ${String(d.detail.command).split('\n')[0].slice(0, 120)}`);
      } else if (d.state === 'ended') {
        push('ended', `${name(sid)} stopped`);
      } else if (d.state === 'error') {
        push('error', `${name(sid)} hit an error`);
      } else if (d.state === 'held_by_terminal') {
        push('terminal', `${name(sid)} went to the terminal`);
      }
    }
  });
  return out.reverse().slice(0, limit);
}

/** The last `state` of a session in the events, or null. */
export function lastStateOf(events, sessionId) {
  const sids = sessionOfEvents(events);
  for (let i = events.length - 1; i >= 0; i -= 1) {
    if (events[i].type === 'state' && (sessionId === undefined || sids[i] === sessionId)) {
      return events[i].data?.state || null;
    }
  }
  return null;
}
