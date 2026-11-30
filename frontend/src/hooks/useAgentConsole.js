/**
 * State and actions of the agent console (/assessments/:id/agent).
 *
 * Data, as in section 4.3 of the backend ↔ aida-agentd contract:
 *   - on load, GET /api/assessments/{id}/agent/events, page by page;
 *   - live, the assessment WebSocket (/api/ws/assessment/{id}): agent_event,
 *     agent_status, and the pending command events AIDA already sends;
 *   - after a reconnection, GET /events?after_id=<last id read over REST>
 *     (the merge drops what the WebSocket already delivered).
 * Approvals are the assessment's pending_commands, decided with the existing
 * /api/pending-commands/{id}/approve|reject routes.
 *
 * Several sessions may run on an assessment: the events of all of them are
 * loaded; the page picks the session it follows, and the actions that take
 * a session id go to /agent/sessions/{sid}/... (without one, the latest).
 *
 * With `demo` (dev builds only) a simulated engine plays recorded events.
 * With `enabled: false` nothing loads (the assessment page mounts the hook
 * before its agent panel or tab is opened).
 */
import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { useWebSocket } from './useWebSocket';
import agentService from '../services/agentService';
import { getAssessmentPolicy } from '../services/llmService';
import commandSettingsService from '../services/commandSettingsService';
import { approvePendingCommand, listPendingCommands, rejectPendingCommand } from '../services/pendingCommandService';
import { mergeEvents, normalizeEvent } from '../utils/agentEvents';

// Tree-shaken from production builds: the fixtures never ship.
const loadDemoEngine = import.meta.env.DEV ? () => import('../components/agent/demo/demoEngine.js') : null;
export const DEMO_AVAILABLE = Boolean(loadDemoEngine);

const settle = async (promise) => {
  try {
    return { ok: true, value: await promise };
  } catch (error) {
    return { ok: false, error };
  }
};

const isStatus = (x) => Boolean(x) && typeof x === 'object' && !Array.isArray(x) && ('session' in x || 'agentd' in x);

/** The real backend: REST calls of agentService; live updates come over the WebSocket (see the hook). */
function createApiEngine(assessmentId, actor) {
  let cursor = null; // last event id read over REST
  const readEvents = async (onRows) => {
    cursor = await agentService.listAllEvents(assessmentId, { afterId: cursor, onPage: onRows });
  };
  const loadPending = async () => (await listPendingCommands(null, assessmentId))?.commands || [];

  return {
    kind: 'api',

    async load(onRows) {
      cursor = null;
      const [status, container, policy, settings, pending] = await Promise.all([
        settle(agentService.getSession(assessmentId)),
        settle(agentService.getContainer(assessmentId)),
        settle(getAssessmentPolicy(assessmentId)),
        settle(commandSettingsService.getSettings()),
        settle(loadPending()),
      ]);
      const missing = (r) => !r.ok && agentService.isMissingRoute(r.error);
      const out = {
        status: status.ok ? status.value : null,
        statusAvailable: status.ok ? true : missing(status) ? false : null,
        statusError: status.ok || missing(status) ? null : agentService.agentErrorMessage(status.error),
        container: container.ok ? container.value : null,
        containerAvailable: container.ok ? true : missing(container) ? false : null,
        policy: policy.ok ? policy.value : null,
        policyError: policy.ok ? null : agentService.agentErrorMessage(policy.error),
        commandSettings: settings.ok ? settings.value : null,
        pending: pending.ok ? pending.value : [],
        eventsError: null,
      };
      if (out.statusAvailable !== false) {
        try {
          await readEvents(onRows);
        } catch (error) {
          if (!agentService.isMissingRoute(error)) out.eventsError = agentService.agentErrorMessage(error);
        }
      }
      return out;
    },

    async resync(onRows) {
      const [status, pending, container] = await Promise.all([
        settle(agentService.getSession(assessmentId)),
        settle(loadPending()),
        settle(agentService.getContainer(assessmentId)),
      ]);
      await readEvents(onRows);
      return {
        status: status.ok ? status.value : undefined,
        pending: pending.ok ? pending.value : undefined,
        container: container.ok ? container.value : undefined,
      };
    },

    async refreshStatus() {
      try {
        return { status: await agentService.getSession(assessmentId), statusAvailable: true };
      } catch (error) {
        if (agentService.isMissingRoute(error)) return { status: null, statusAvailable: false };
        throw error;
      }
    },

    refreshPending: loadPending,
    create: (body) => agentService.createAgentSession(assessmentId, body),
    messageTo: (sid, text) => agentService.messageAgentSession(assessmentId, sid, text),
    interruptOne: (sid) => agentService.interruptAgentSession(assessmentId, sid),
    stopOne: (sid) => agentService.stopAgentSession(assessmentId, sid),
    patchOne: (sid, body) => agentService.patchAgentSession(assessmentId, sid, body),
    releaseOne: (sid) => agentService.releaseAgentSessionTerminal(assessmentId, sid),
    stopWorker: (sid, agentId) => agentService.stopAgentWorker(assessmentId, sid, agentId),
    start: (body) => agentService.startSession(assessmentId, body),
    message: (text) => agentService.sendSessionMessage(assessmentId, text),
    interrupt: () => agentService.interruptSession(assessmentId),
    stop: () => agentService.stopSession(assessmentId),
    patch: (body) => agentService.updateSession(assessmentId, body),
    releaseTerminal: () => agentService.releaseTerminal(assessmentId),
    recreateContainer: () => agentService.recreateContainer(assessmentId),
    approve: (id) => approvePendingCommand(id, actor),
    reject: (id, reason) => rejectPendingCommand(id, actor, reason),
    connect: () => () => {},
    dispose: () => {},
  };
}

const initialState = () => ({
  phase: 'loading', // loading · ready · failed
  error: null,
  events: [],
  status: null,
  statusAvailable: null, // false: the 1c routes are missing
  statusError: null,
  container: null,
  containerAvailable: null,
  policy: null,
  policyError: null,
  commandSettings: null,
  pending: [],
  eventsError: null,
  optimistic: [], // messages sent, not yet echoed as message.user
});

/** The newest `state` events move the sessions' states (when agent_status lags). */
function applyStateEvents(status, fresh) {
  if (!status) return status;
  let next = status;
  for (const e of fresh) {
    if (e.type !== 'state' || !e.data?.state) continue;
    if (next.session && (!e.sessionId || e.sessionId === next.session.id)) {
      next = { ...next, session: { ...next.session, state: e.data.state } };
    }
    if (e.sessionId && Array.isArray(next.sessions) && next.sessions.some((x) => x.id === e.sessionId)) {
      next = { ...next, sessions: next.sessions.map((x) => (x.id === e.sessionId ? { ...x, state: e.data.state } : x)) };
    }
  }
  return next;
}

function reducer(state, action) {
  switch (action.type) {
    case 'reset':
      return initialState();
    case 'loaded': {
      const r = action.result;
      return {
        ...state,
        phase: 'ready',
        status: r.status ?? state.status,
        statusAvailable: r.statusAvailable ?? null,
        statusError: r.statusError ?? null,
        container: r.container ?? null,
        containerAvailable: r.containerAvailable ?? null,
        policy: r.policy ?? null,
        policyError: r.policyError ?? null,
        commandSettings: r.commandSettings ?? null,
        pending: r.pending ?? [],
        eventsError: r.eventsError ?? null,
      };
    }
    case 'failed':
      return { ...state, phase: 'failed', error: action.error };
    case 'events': {
      const fresh = (action.rows || []).map(normalizeEvent).filter(Boolean);
      const events = mergeEvents(state.events, fresh);
      if (events === state.events) return state;
      const echoed = (o) => fresh.some((e) => e.type === 'message.user' && !e.data?.parent_tool_use_id
        && e.id > (o.afterId ?? -1) && String(e.data?.text || '').trim() === o.text.trim());
      return {
        ...state,
        events,
        status: applyStateEvents(state.status, fresh),
        optimistic: state.optimistic.filter((o) => !echoed(o)),
      };
    }
    case 'status':
      return isStatus(action.status) ? { ...state, status: action.status, statusAvailable: true } : state;
    case 'statusAvailable':
      return { ...state, statusAvailable: action.value, status: action.value ? state.status : null };
    case 'pending':
      return Array.isArray(action.pending) ? { ...state, pending: action.pending } : state;
    case 'container':
      return action.container ? { ...state, container: action.container, containerAvailable: true } : state;
    case 'commandSettings':
      return action.settings ? { ...state, commandSettings: action.settings } : state;
    case 'optimistic':
      return { ...state, optimistic: [...state.optimistic, action.entry] };
    case 'optimistic-update':
      return { ...state, optimistic: state.optimistic.map((o) => (o.id === action.id ? { ...o, ...action.patch } : o)) };
    case 'optimistic-dismiss':
      return { ...state, optimistic: state.optimistic.filter((o) => o.id !== action.id) };
    default:
      return state;
  }
}

export function useAgentConsole(assessmentId, {
  demo = null, actor = 'admin', enabled = true, socket = null,
} = {}) {
  // The assessment socket is opened in demo mode too (hooks can't be
  // conditional), but nothing listens to it then. `socket`: the page's own
  // (useWebSocket of the same assessment), instead of a second one.
  const own = useWebSocket(assessmentId, { enabled: !socket });
  const { subscribe, isConnected, lastError, connect: reconnectSocket } = socket || own;
  const [state, dispatch] = useReducer(reducer, undefined, initialState);
  const engineRef = useRef(null);
  const stateRef = useRef(state);
  const lastIdRef = useRef(-1);
  const connectedRef = useRef(false);
  const loadedRef = useRef(false); // set when the load ends, before React re-renders
  const resyncing = useRef(false);
  const [everConnected, setEverConnected] = useState(false);
  const useDemo = Boolean(demo && loadDemoEngine);

  useEffect(() => {
    stateRef.current = state;
  });

  const ingest = useCallback((rows) => {
    if (!rows?.length) return;
    for (const r of rows) {
      const id = Number(r?.id ?? r?.event?.id);
      if (Number.isFinite(id) && id > lastIdRef.current) lastIdRef.current = id;
    }
    dispatch({ type: 'events', rows });
  }, []);

  const refreshPending = useCallback(async () => {
    const engine = engineRef.current;
    if (!engine) return;
    try {
      dispatch({ type: 'pending', pending: await engine.refreshPending() });
    } catch {
      // best effort: the cards stay as they are
    }
  }, []);

  const refreshStatus = useCallback(async () => {
    const engine = engineRef.current;
    if (!engine) return;
    try {
      const r = await engine.refreshStatus();
      if (r.statusAvailable === false) dispatch({ type: 'statusAvailable', value: false });
      else dispatch({ type: 'status', status: r.status });
    } catch {
      // keep the last known status
    }
  }, []);

  const resync = useCallback(async () => {
    const engine = engineRef.current;
    if (!engine || resyncing.current || !loadedRef.current) return;
    if (stateRef.current.statusAvailable === false) return;
    resyncing.current = true;
    try {
      const r = await engine.resync(ingest);
      if (engineRef.current !== engine) return;
      if (r.status !== undefined) dispatch({ type: 'status', status: r.status });
      if (r.pending !== undefined) dispatch({ type: 'pending', pending: r.pending });
      if (r.container !== undefined) dispatch({ type: 'container', container: r.container });
    } catch {
      // the next reconnection tries again
    } finally {
      resyncing.current = false;
    }
  }, [ingest]);

  // Load (and reload when the assessment or the demo mode changes).
  useEffect(() => {
    if (!enabled) return undefined;
    let cancelled = false;
    let engine = null;
    let disconnect = null;
    lastIdRef.current = -1;
    loadedRef.current = false;
    dispatch({ type: 'reset' });
    (async () => {
      if (useDemo) {
        const mod = await loadDemoEngine();
        if (cancelled) return;
        engine = mod.createDemoEngine({ assessmentId, mode: demo });
      } else {
        engine = createApiEngine(assessmentId, actor);
      }
      engineRef.current = engine;
      const onRows = (rows) => {
        if (!cancelled) ingest(rows);
      };
      disconnect = engine.connect({
        onEvents: onRows,
        onStatus: (status) => !cancelled && dispatch({ type: 'status', status }),
        onPending: (pending) => !cancelled && dispatch({ type: 'pending', pending }),
      });
      const result = await engine.load(onRows);
      if (cancelled) return;
      if (result.events?.length) ingest(result.events);
      loadedRef.current = true;
      stateRef.current = { ...stateRef.current, statusAvailable: result.statusAvailable };
      dispatch({ type: 'loaded', result });
      // Events written between the last page and the socket's first message.
      if (!useDemo && connectedRef.current) resync();
    })().catch((error) => {
      if (!cancelled) dispatch({ type: 'failed', error: agentService.agentErrorMessage(error) });
    });
    return () => {
      cancelled = true;
      disconnect?.();
      engine?.dispose();
      if (engineRef.current === engine) engineRef.current = null;
    };
  }, [assessmentId, demo, useDemo, actor, ingest, resync, enabled]);

  // Live updates over the assessment WebSocket.
  useEffect(() => {
    if (useDemo || !enabled) return undefined;
    const ours = (data, message) => {
      const owner = data?.assessment_id ?? message?.assessment_id;
      return owner === undefined || owner === null || Number(owner) === Number(assessmentId);
    };
    const offs = [
      subscribe('agent_event', (data, message) => {
        if (ours(data, message)) ingest([data]);
      }),
      subscribe('agent_status', (data, message) => {
        if (ours(data, message)) dispatch({ type: 'status', status: data });
      }),
      subscribe('command_pending_approval', (data) => {
        if (ours(data)) refreshPending();
      }),
      subscribe('command_approved', (data) => {
        if (ours(data)) refreshPending();
      }),
      subscribe('command_rejected', (data) => {
        if (ours(data)) refreshPending();
      }),
      subscribe('command_timeout', () => refreshPending()),
      // Changed on the Commands page: the rail shows what applies now.
      subscribe('command_settings_updated', (data) => dispatch({ type: 'commandSettings', settings: data })),
    ];
    return () => offs.forEach((off) => off());
  }, [useDemo, subscribe, assessmentId, ingest, refreshPending, enabled]);

  // Back online: read what was missed.
  useEffect(() => {
    if (isConnected && !connectedRef.current && !useDemo) resync();
    if (isConnected) setEverConnected(true);
    connectedRef.current = isConnected;
  }, [isConnected, useDemo, resync]);

  const applyStatus = useCallback((res) => {
    if (isStatus(res)) dispatch({ type: 'status', status: res });
    else refreshStatus();
  }, [refreshStatus]);

  /**
   * Send what the composer holds.
   *   mode "message": to the session (POST /sessions/{sid}/message: during the
   *                   run, or a new turn, resuming it when it has no process);
   *                   without a session id, POST /session/message (the latest)
   *   mode "resume":  the same with a session id; without one, POST /session
   *                   with resume
   *   mode "start":   a new session next to the others (POST /sessions: kind,
   *                   title, forkFrom to start as a copy of a conversation)
   * Resolves to the id of the session the text went to, when known.
   */
  const send = useCallback(async (text, {
    mode = 'message', sessionId = null, model, approvalMode, kind, title, forkFrom,
  } = {}) => {
    const engine = engineRef.current;
    if (!engine) throw new Error('The console is not ready yet.');
    const entry = {
      id: `local-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`, text, at: new Date().toISOString(),
      afterId: lastIdRef.current, status: 'sending', mode, sessionId: mode === 'start' ? null : sessionId,
    };
    dispatch({ type: 'optimistic', entry });
    try {
      let target = sessionId;
      if ((mode === 'message' || mode === 'resume') && sessionId && engine.messageTo) {
        applyStatus(await engine.messageTo(sessionId, text));
      } else if (mode === 'message') {
        await engine.message(text);
      } else if (mode === 'start' && engine.create) {
        const body = { prompt: text };
        if (model) body.model = model;
        if (approvalMode) body.approval_mode = approvalMode;
        if (kind) body.kind = kind;
        if (title) body.title = title;
        if (forkFrom) body.fork_from = forkFrom;
        const res = await engine.create(body);
        applyStatus(res);
        target = res?.session?.id || null;
        dispatch({ type: 'optimistic-update', id: entry.id, patch: { sessionId: target } });
      } else {
        const body = { prompt: text };
        if (model) body.model = model;
        if (approvalMode) body.approval_mode = approvalMode;
        if (mode === 'resume') {
          body.resume = true;
          if (sessionId) body.session_id = sessionId;
        }
        const res = await engine.start(body);
        applyStatus(res);
        target = res?.session?.id || target;
      }
      dispatch({ type: 'optimistic-update', id: entry.id, patch: { status: 'sent' } });
      return target;
    } catch (error) {
      dispatch({ type: 'optimistic-dismiss', id: entry.id });
      throw new Error(agentService.agentErrorMessage(error));
    }
  }, [applyStatus]);

  const call = useCallback(async (name, ...args) => {
    const engine = engineRef.current;
    if (!engine) throw new Error('The console is not ready yet.');
    try {
      return await engine[name](...args);
    } catch (error) {
      throw new Error(agentService.agentErrorMessage(error));
    }
  }, []);

  const interrupt = useCallback(async () => applyStatus(await call('interrupt')), [call, applyStatus]);
  const stop = useCallback(async () => applyStatus(await call('stop')), [call, applyStatus]);
  // One session of several (its id); the latest without one.
  const interruptSession = useCallback(async (sid) => applyStatus(await call(sid && engineRef.current?.interruptOne ? 'interruptOne' : 'interrupt', sid)), [call, applyStatus]);
  const stopSession = useCallback(async (sid) => applyStatus(await call(sid && engineRef.current?.stopOne ? 'stopOne' : 'stop', sid)), [call, applyStatus]);
  const patchSession = useCallback(async (sid, body) => applyStatus(await call('patchOne', sid, body)), [call, applyStatus]);
  const releaseSessionTerminal = useCallback(async (sid) => applyStatus(await call(sid && engineRef.current?.releaseOne ? 'releaseOne' : 'releaseTerminal', sid)), [call, applyStatus]);
  const stopWorker = useCallback(async (sid, agentId) => applyStatus(await call('stopWorker', sid, agentId)), [call, applyStatus]);
  const releaseTerminal = useCallback(async () => applyStatus(await call('releaseTerminal')), [call, applyStatus]);
  const updateSession = useCallback(async (body) => applyStatus(await call('patch', body)), [call, applyStatus]);
  const recreateContainer = useCallback(async () => {
    const container = await call('recreateContainer');
    dispatch({ type: 'container', container });
    refreshStatus();
  }, [call, refreshStatus]);

  /** Approve or deny a pending command; resolves to the row as recorded, or rejects with the route's error. */
  const decide = useCallback(async (pendingId, approve, reason) => {
    const engine = engineRef.current;
    if (!engine) throw new Error('The console is not ready yet.');
    try {
      return approve ? await engine.approve(pendingId) : await engine.reject(pendingId, reason || '');
    } finally {
      refreshPending();
    }
  }, [refreshPending]);

  const reload = useCallback(() => {
    const engine = engineRef.current;
    if (!engine) return;
    dispatch({ type: 'reset' });
    lastIdRef.current = -1;
    loadedRef.current = false;
    (async () => {
      const result = await engine.load(ingest);
      if (engineRef.current !== engine) return;
      if (result.events?.length) ingest(result.events);
      loadedRef.current = true;
      dispatch({ type: 'loaded', result });
    })().catch((error) => dispatch({ type: 'failed', error: agentService.agentErrorMessage(error) }));
  }, [ingest]);

  return {
    ...state,
    demo: useDemo ? demo : null,
    live: useDemo ? 'demo'
      : isConnected ? 'connected'
        : lastError === 'Max reconnection attempts reached' ? 'offline'
          : everConnected ? 'reconnecting' : 'connecting',
    reconnect: reconnectSocket,
    reload,
    send,
    interrupt,
    stop,
    interruptSession,
    stopSession,
    patchSession,
    releaseSessionTerminal,
    stopWorker,
    releaseTerminal,
    updateSession,
    recreateContainer,
    decide,
    refreshPending,
    refreshStatus,
  };
}
