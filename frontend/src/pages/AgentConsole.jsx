import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import apiClient from '../services/api';
import { useAuth } from '../contexts/AuthContext';
import { DEMO_AVAILABLE, useAgentConsole } from '../hooks/useAgentConsole';
import { useHostLaunch } from '../hooks/useHostLaunch';
import AgentStatusPill from '../components/agent/AgentStatusPill';
import AgentThread from '../components/agent/AgentThread';
import AgentComposer from '../components/agent/AgentComposer';
import AgentRail from '../components/agent/AgentRail';
import TerminalLaunch from '../components/agent/TerminalLaunch';
import { AlertTriangle, ArrowLeft, Bot, ChevronDown, ChevronRight, Loader2, Pause, RefreshCw, RotateCcw, Square, Terminal } from '../components/icons';
import {
  buildThread, flattenCalls, latestSessionId, listSessions, mergeWorkers, parseServerDate, sessionStats, workersFromEvents,
} from '../utils/agentEvents';
import { matchApprovals } from '../utils/agentApproval';
import { canStop, composerMode, effectiveAgentState, isActiveState } from '../utils/agentStatus';

const DEMO_MODES = { 1: 'paused', paused: 'paused', live: 'live', done: 'done' };

const HEADER_BUTTON = 'inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium rounded-md border transition-colors disabled:cursor-not-allowed disabled:opacity-40';
const NEUTRAL_BUTTON = `${HEADER_BUTTON} text-neutral-700 dark:text-neutral-200 bg-white dark:bg-neutral-800 border-neutral-200 dark:border-neutral-600 hover:bg-neutral-50 dark:hover:bg-neutral-700`;

const LiveIndicator = ({ live, onRetry }) => {
  if (live === 'demo') {
    return <span className="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-medium text-violet-700 dark:border-violet-800 dark:bg-violet-950/40 dark:text-violet-300">Demo</span>;
  }
  if (live === 'connected') {
    return <span className="inline-flex items-center gap-1 text-[11px] text-neutral-500 dark:text-neutral-400" title="Live: events arrive as they happen"><span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden />Live</span>;
  }
  if (live === 'offline') {
    return (
      <button type="button" onClick={onRetry} className="inline-flex items-center gap-1 text-[11px] text-red-600 hover:underline dark:text-red-400">
        <span className="h-1.5 w-1.5 rounded-full bg-red-500" aria-hidden />Offline · Retry
      </button>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 text-[11px] text-amber-600 dark:text-amber-400">
      <span className="h-1.5 w-1.5 rounded-full bg-amber-500 animate-pulse" aria-hidden />
      {live === 'reconnecting' ? 'Reconnecting…' : 'Connecting…'}
    </span>
  );
};

const Banner = ({ tone = 'neutral', children }) => {
  const tones = {
    neutral: 'border-neutral-200 bg-neutral-50 text-neutral-700 dark:border-neutral-700 dark:bg-neutral-900 dark:text-neutral-300',
    red: 'border-red-200 bg-red-50 text-red-700 dark:border-red-900/60 dark:bg-red-950/30 dark:text-red-300',
    violet: 'border-violet-200 bg-violet-50 text-violet-800 dark:border-violet-900/60 dark:bg-violet-950/30 dark:text-violet-200',
    amber: 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200',
  };
  return <div className={`flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border px-3 py-2 text-xs ${tones[tone]}`}>{children}</div>;
};

const when = (at) => {
  const d = parseServerDate(at);
  return d ? d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
};

/**
 * The agent console of an assessment, full screen (/assessments/:id/agent,
 * ?session=<id> for one session of several): the thread of the session,
 * approvals in the thread, the message box, and the rail (model, approvals,
 * budget, activity, container, earlier sessions). The assessment page has
 * the same agent in its panel (⌘J).
 *
 * Dev builds: ?demo=1 | live | done plays recorded events instead of the API.
 */
const AgentConsole = () => {
  const { id } = useParams();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const demoParam = searchParams.get('demo');
  const followParam = searchParams.get('session');
  const demo = DEMO_AVAILABLE && demoParam ? DEMO_MODES[demoParam] || 'paused' : null;
  const { user } = useAuth();
  const agent = useAgentConsole(id, { demo, actor: user?.username || 'admin' });
  const { events, status, statusAvailable, pending, policy, commandSettings, container } = agent;

  const [assessment, setAssessment] = useState(null);
  const [assessmentMissing, setAssessmentMissing] = useState(false);
  const [viewing, setViewing] = useState(null); // an earlier session id; null: the current one
  const [draftModel, setDraftModel] = useState(null);
  const [draftApproval, setDraftApproval] = useState('settings');
  const [newSession, setNewSession] = useState(false);
  const [modelError, setModelError] = useState(null);
  const [actionError, setActionError] = useState(null);
  const [busyAction, setBusyAction] = useState(null);
  const [confirmStop, setConfirmStop] = useState(false);
  const [terminalOpen, setTerminalOpen] = useState(false);
  const terminalRef = useRef(null);
  const host = useHostLaunch(assessment?.name || '', terminalOpen);

  useEffect(() => {
    let cancelled = false;
    setAssessment(null);
    setAssessmentMissing(false);
    setViewing(null);
    apiClient.get(`/assessments/${id}`)
      .then((r) => !cancelled && setAssessment(r.data))
      .catch((e) => {
        if (!cancelled && e.response?.status === 404) setAssessmentMissing(true);
      });
    return () => {
      cancelled = true;
    };
  }, [id]);

  // The Stop button asks once more, for 4 s.
  useEffect(() => {
    if (!confirmStop) return undefined;
    const t = setTimeout(() => setConfirmStop(false), 4000);
    return () => clearTimeout(t);
  }, [confirmStop]);

  useEffect(() => {
    if (!terminalOpen) return undefined;
    const onDown = (e) => {
      if (terminalRef.current && !terminalRef.current.contains(e.target)) setTerminalOpen(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setTerminalOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [terminalOpen]);

  const sessions = useMemo(() => listSessions(events), [events]);
  // The session followed: ?session=, else the status's (the latest).
  const currentId = followParam || status?.session?.id || latestSessionId(events);
  const followed = (status?.sessions || []).find((x) => x.id === currentId)
    || (status?.session?.id === currentId ? status.session : null);
  const followedStatus = followed ? { ...status, session: followed } : status;
  const viewingId = viewing && sessions.some((s) => s.id === viewing) ? viewing : currentId;
  const viewingEarlier = Boolean(viewingId && currentId && viewingId !== currentId);
  const items = useMemo(() => buildThread(events, viewingId ?? undefined), [events, viewingId]);
  // Approvals are matched against every session's calls, so a request lands under its own call.
  const allCalls = useMemo(() => flattenCalls(buildThread(events)), [events]);
  const approvals = useMemo(() => matchApprovals(allCalls, pending), [allCalls, pending]);
  const waitingApproval = pending.some((p) => p.status === 'pending' && (p.phase === 'agent' || [...approvals.byTool.values()].includes(p)));
  const state = effectiveAgentState({ statusAvailable, status: followedStatus, waitingApproval });
  const stats = useMemo(() => sessionStats(events, viewingId ?? undefined), [events, viewingId]);
  // The lead's workers (one per mission): live from the events, cost and
  // waiting commands from the backend (latest session only).
  const statusWorkers = followed?.workers || status?.workers;
  const workers = useMemo(() => {
    const fromEvents = workersFromEvents(events, viewingId ?? undefined);
    return viewingEarlier ? fromEvents : mergeWorkers(fromEvents, statusWorkers);
  }, [events, viewingId, viewingEarlier, statusWorkers]);
  const workersByTool = useMemo(
    () => new Map(workers.filter((w) => w.toolUseId).map((w) => [w.toolUseId, w])),
    [workers],
  );
  const earlier = useMemo(() => sessions.filter((s) => s.id !== currentId).reverse(), [sessions, currentId]);
  const comp = composerMode({ state, viewingId, currentId, budget: status?.budget });

  const allowed = policy?.allowed_models || [];
  const sessionLive = Boolean(followed) && !['ended', 'error'].includes(followed.state) && state !== 'unavailable';
  // A new start only proposes a model the assessment allows now: the provider
  // (and so the list) may have changed since the last session.
  const allowedOr = (m) => (m && (!allowed.length || allowed.includes(m)) ? m : null);
  const model = sessionLive ? followed.model
    : (allowedOr(draftModel) || allowedOr(followed?.model) || allowedOr(policy?.agent_model) || allowed[0] || '');
  const approvalMode = sessionLive ? (followed.approval_mode || 'settings') : draftApproval;
  const viewedSession = sessions.find((s) => s.id === viewingId);

  const run = async (name, fn) => {
    setBusyAction(name);
    setActionError(null);
    try {
      await fn();
    } catch (e) {
      setActionError(e.message);
    } finally {
      setBusyAction(null);
    }
  };

  const onModelChange = async (m) => {
    setModelError(null);
    if (!sessionLive) {
      setDraftModel(m);
      return;
    }
    try {
      await (currentId ? agent.patchSession(currentId, { model: m }) : agent.updateSession({ model: m }));
    } catch (e) {
      setModelError(e.message);
    }
  };

  const onApprovalModeChange = (mode) => {
    if (!sessionLive) {
      setDraftApproval(mode);
      return;
    }
    run('approval', () => (currentId ? agent.patchSession(currentId, { approval_mode: mode }) : agent.updateSession({ approval_mode: mode })));
  };

  const onSend = async (text, mode) => {
    const opts = { model: model || undefined, approvalMode };
    if (mode === 'message') {
      await agent.send(text, { mode: 'message', sessionId: currentId });
      return;
    }
    const sid = await agent.send(text, { mode, sessionId: mode === 'resume' ? comp.sessionId : null, ...opts });
    setViewing(null);
    setNewSession(false);
    // A new session sits next to the others: follow it.
    if (mode === 'start' && sid) navigate({ search: `?session=${encodeURIComponent(sid)}` });
  };

  // From the Agents list: bring the worker's thread into view, briefly outlined.
  const focusWorker = (toolUseId) => {
    const el = document.getElementById(`worker-${toolUseId}`);
    if (!el) return;
    el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    el.classList.add('ring-2', 'ring-primary-300', 'dark:ring-primary-700');
    window.setTimeout(() => el.classList.remove('ring-2', 'ring-primary-300', 'dark:ring-primary-700'), 1600);
  };

  const onStop = () => {
    if (!confirmStop) {
      setConfirmStop(true);
      return;
    }
    setConfirmStop(false);
    run('stop', () => agent.stopSession(currentId));
  };

  if (assessmentMissing) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="text-center">
          <h1 className="text-2xl font-bold text-neutral-900 dark:text-neutral-100 mb-2">Assessment not found</h1>
          <Link to="/assessments" className="text-sm text-primary-700 hover:underline dark:text-primary-400">Back to Assessments</Link>
        </div>
      </div>
    );
  }

  const unavailable = statusAvailable === false;
  const loading = agent.phase === 'loading';
  const disabledNote = {
    unavailable: 'The agent console needs a newer AIDA backend. Use Open in terminal meanwhile.',
    terminal: 'The terminal holds this session (aida run). Take it back to write here.',
    budget: <>Budget reached: the agent can’t call its model anymore. Raise the budget in <Link to="/settings?tab=ai" className="underline underline-offset-2">Settings › AI</Link> to go on.</>,
    busy: 'A session is running. Stop it to resume this earlier one.',
  }[comp.reason] || null;

  const banner = (
    <>
      {agent.demo && (
        <Banner tone="violet">
          <span><strong className="font-semibold">Demo:</strong> recorded events, nothing reaches AIDA or a model.</span>
          <span className="flex items-center gap-2">
            {[['1', 'Paused on approval'], ['live', 'Live'], ['done', 'Finished']].map(([m, label]) => (
              <Link key={m} to={`?demo=${m}`} className={`underline-offset-2 hover:underline ${DEMO_MODES[m] === agent.demo ? 'font-semibold' : ''}`}>{label}</Link>
            ))}
            <Link to={`/assessments/${id}/agent`} className="underline-offset-2 hover:underline">Leave demo</Link>
          </span>
        </Banner>
      )}
      {(agent.statusError || agent.eventsError || agent.error) && (
        <Banner tone="red">
          <AlertTriangle className="w-3.5 h-3.5" aria-hidden />
          <span>{agent.error || agent.statusError || agent.eventsError}</span>
          <button type="button" onClick={agent.reload} className="inline-flex items-center gap-1 font-medium underline-offset-2 hover:underline"><RefreshCw className="w-3 h-3" aria-hidden />Retry</button>
        </Banner>
      )}
      {viewingEarlier && (
        <Banner>
          <RotateCcw className="w-3.5 h-3.5" aria-hidden />
          <span>Earlier session · {when(viewedSession?.startedAt)}{viewedSession?.model ? ` · ${viewedSession.model}` : ''}</span>
          <button type="button" onClick={() => setViewing(null)} className="inline-flex items-center gap-1 font-medium underline-offset-2 hover:underline">
            <ArrowLeft className="w-3 h-3" aria-hidden />Back to the latest session
          </button>
        </Banner>
      )}
      {viewingEarlier && waitingApproval && (
        <Banner tone="amber">
          <span>The agent waits for your approval in the latest session.</span>
          <button type="button" onClick={() => setViewing(null)} className="font-medium underline-offset-2 hover:underline">Show it</button>
        </Banner>
      )}
    </>
  );

  const empty = unavailable ? (
    <div className="mx-auto mt-10 max-w-md rounded-lg border border-dashed border-neutral-300 p-6 text-center dark:border-neutral-600">
      <Bot className="mx-auto h-8 w-8 text-neutral-400" aria-hidden />
      <h2 className="mt-2 text-base font-semibold text-neutral-900 dark:text-neutral-100">Agent not available yet</h2>
      <p className="mt-1 text-sm text-neutral-500 dark:text-neutral-400">
        This AIDA backend doesn’t serve the agent console yet. You can still run the agent with <strong className="font-medium">Open in terminal</strong>.
      </p>
      <div className="mt-4 flex items-center justify-center gap-3 text-sm">
        <button type="button" onClick={agent.reload} className="inline-flex items-center gap-1.5 rounded-md border border-neutral-300 px-3 py-1.5 text-neutral-700 hover:bg-neutral-50 dark:border-neutral-600 dark:text-neutral-200 dark:hover:bg-neutral-800">
          <RefreshCw className="w-3.5 h-3.5" aria-hidden />Check again
        </button>
        {DEMO_AVAILABLE && <Link to="?demo=1" className="text-primary-700 hover:underline dark:text-primary-400">Preview with a recorded run</Link>}
      </div>
    </div>
  ) : loading ? (
    <div className="flex items-center justify-center gap-2 py-16 text-sm text-neutral-500 dark:text-neutral-400">
      <Loader2 className="w-4 h-4 animate-spin" aria-hidden />Loading the agent’s events…
    </div>
  ) : (
    <div className="mx-auto mt-10 max-w-md text-center">
      <Bot className="mx-auto h-8 w-8 text-neutral-300 dark:text-neutral-600" aria-hidden />
      <h2 className="mt-2 text-base font-semibold text-neutral-900 dark:text-neutral-100">No agent session yet</h2>
      <p className="mt-1 text-sm text-neutral-500 dark:text-neutral-400">
        Tell the agent what to test below. It starts in this assessment’s own container, and its commands follow your approval settings.
      </p>
    </div>
  );

  return (
    <div className="flex flex-col gap-3 lg:h-[calc(100vh-6.5rem)] lg:min-h-[34rem]">
      <header className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <nav aria-label="Breadcrumb" className="flex min-w-0 items-center gap-1.5 text-sm">
          <Link to={`/assessments/${id}`} className="truncate text-neutral-500 hover:text-neutral-800 dark:text-neutral-400 dark:hover:text-neutral-100">
            {assessment?.name || 'Assessment'}
          </Link>
          <ChevronRight className="w-3.5 h-3.5 flex-shrink-0 text-neutral-400" aria-hidden />
          <h1 className="font-semibold text-neutral-900 dark:text-neutral-100">Agent</h1>
        </nav>
        <AgentStatusPill state={state} />
        {statusAvailable !== false && <LiveIndicator live={agent.live} onRetry={agent.reconnect} />}

        <div className="ml-auto flex flex-wrap items-center gap-2">
          {state === 'held_by_terminal' && (
            <button type="button" onClick={() => run('takeback', () => agent.releaseSessionTerminal(currentId))} disabled={busyAction !== null} className={NEUTRAL_BUTTON}>
              <RotateCcw className="w-3.5 h-3.5" aria-hidden />{busyAction === 'takeback' ? 'Taking back…' : 'Take back'}
            </button>
          )}
          <button type="button" onClick={() => run('interrupt', () => agent.interruptSession(currentId))} disabled={!isActiveState(state) || busyAction !== null} className={NEUTRAL_BUTTON} title="Stop the current step; the session stays open for your next message">
            <Pause className="w-3.5 h-3.5" aria-hidden />{busyAction === 'interrupt' ? 'Interrupting…' : 'Interrupt'}
          </button>
          <button
            type="button"
            onClick={onStop}
            disabled={!canStop(state) || busyAction !== null}
            className={confirmStop
              ? `${HEADER_BUTTON} border-red-300 bg-red-50 text-red-700 hover:bg-red-100 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300`
              : NEUTRAL_BUTTON}
            title="End the session (it can be resumed later)"
          >
            <Square className="w-3.5 h-3.5" aria-hidden />{busyAction === 'stop' ? 'Stopping…' : confirmStop ? 'Confirm stop' : 'Stop'}
          </button>
          <div className="relative" ref={terminalRef}>
            <button type="button" onClick={() => setTerminalOpen((v) => !v)} className={NEUTRAL_BUTTON} aria-haspopup="dialog" aria-expanded={terminalOpen} disabled={!assessment}>
              <Terminal className="w-3.5 h-3.5" aria-hidden />Open in terminal<ChevronDown className="w-3 h-3" aria-hidden />
            </button>
            {terminalOpen && assessment && (
              <div role="dialog" aria-label="Open in terminal" className="absolute right-0 top-full z-50 mt-2 w-80 rounded-lg border border-neutral-200 bg-white p-4 shadow-xl dark:border-neutral-700 dark:bg-neutral-800">
                <h2 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Open in terminal</h2>
                <p className="mt-1 mb-3 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
                  Claude Code in a terminal (<code className="font-mono">aida run</code>), in the same container.
                  {isActiveState(state) && ' With a session running here, the terminal takes it over: the console then only watches until you take it back.'}
                </p>
                <TerminalLaunch host={host} />
              </div>
            )}
          </div>
        </div>
      </header>

      {actionError && (
        <Banner tone="red">
          <AlertTriangle className="w-3.5 h-3.5" aria-hidden />
          <span>{actionError}</span>
          <button type="button" onClick={() => setActionError(null)} className="font-medium underline-offset-2 hover:underline">Dismiss</button>
        </Banner>
      )}

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1fr)_18rem]">
        <div className="flex h-[75vh] min-h-0 flex-col overflow-hidden rounded-lg border border-neutral-200 bg-white dark:border-neutral-700 dark:bg-neutral-800 lg:h-auto">
          <AgentThread
            items={unavailable || loading ? [] : items}
            assessmentId={id}
            approvals={viewingEarlier ? { byTool: approvals.byTool, unmatched: [] } : approvals}
            approvalContext={{
              approvalMode: followed?.approval_mode,
              executionMode: commandSettings?.execution_mode,
              timeoutSeconds: commandSettings?.timeout_seconds,
            }}
            onDecide={agent.decide}
            onApprovalExpire={agent.refreshPending}
            optimistic={viewingEarlier ? [] : agent.optimistic}
            banner={banner}
            empty={empty}
            working={!viewingEarlier && (state === 'running' || state === 'starting')}
            workersByTool={workersByTool}
          />
          <AgentComposer
            mode={agent.phase === 'ready' ? comp.mode : null}
            running={isActiveState(state)}
            disabledNote={agent.phase === 'failed' ? 'The console could not load. Retry above.' : loading ? null : disabledNote}
            resumeLabel={comp.mode === 'resume' && viewingEarlier ? `the session of ${when(viewedSession?.startedAt)}` : null}
            onCancelResume={viewingEarlier ? () => setViewing(null) : null}
            allowNewSession={comp.mode === 'resume' && !viewingEarlier}
            newSession={newSession}
            onToggleNewSession={setNewSession}
            onSend={onSend}
          />
        </div>

        <aside className="min-h-0 overflow-y-auto rounded-lg border border-neutral-200 bg-white dark:border-neutral-700 dark:bg-neutral-800" aria-label="Agent settings and activity">
          <AgentRail
            lead={{ state: viewingEarlier ? 'ended' : state }}
            workers={workers}
            maxWorkers={status?.max_workers ?? null}
            onFocusWorker={focusWorker}
            models={allowed}
            model={model}
            onModelChange={onModelChange}
            modelNote={sessionLive ? 'Applies from the agent’s next turn.' : 'Used when the agent starts.'}
            modelError={modelError}
            approvalMode={approvalMode}
            onApprovalModeChange={onApprovalModeChange}
            commandSettings={commandSettings}
            budget={status?.budget}
            policy={policy}
            stats={stats}
            container={container || (status?.container ? { state: status.container } : null)}
            containerAvailable={agent.containerAvailable}
            onRecreateContainer={isActiveState(state) || state === 'held_by_terminal' ? null : agent.recreateContainer}
            agentd={status?.agentd}
            sessions={earlier}
            viewingId={viewingId}
            currentId={currentId}
            onView={(sid) => setViewing(sid)}
            onResume={(sid) => setViewing(sid)}
            canResume={!isActiveState(state) && state !== 'held_by_terminal' && !unavailable}
            disabled={unavailable || busyAction === 'approval'}
          />
        </aside>
      </div>
    </div>
  );
};

export default AgentConsole;
