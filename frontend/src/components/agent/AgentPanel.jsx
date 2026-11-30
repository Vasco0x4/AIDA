import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Maximize2 } from 'lucide-react';
import AgentThread from './AgentThread';
import AgentComposer from './AgentComposer';
import AgentStatusPill from './AgentStatusPill';
import MetricsStrip from './MetricsStrip';
import { AgentsSection } from './AgentRail';
import { AlertTriangle, Bot, ChevronDown, Loader2, Pause, Plus, RotateCcw, X } from '../icons';
import { buildThread, flattenCalls, mergeWorkers, parseServerDate, workersFromEvents } from '../../utils/agentEvents';
import { matchApprovals } from '../../utils/agentApproval';
import { agentStateInfo, composerMode, isActiveState, sessionState } from '../../utils/agentStatus';

/**
 * The agent, docked beside the assessment (⌘J): one session at a time, the
 * one picked at the top. Its numbers (context, commands, findings), its lead
 * and workers, the thread with the approvals, and the message box. Every
 * session of the assessment runs in the same container; the full-screen
 * console is one click away.
 */

const DOT = {
  green: 'bg-emerald-500', sky: 'bg-sky-500', amber: 'bg-amber-500', red: 'bg-red-500',
  violet: 'bg-violet-500', gray: 'bg-neutral-400 dark:bg-neutral-500',
};
const since = (at) => {
  const d = parseServerDate(at);
  if (!d) return '';
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : d.toLocaleDateString([], { month: 'short', day: 'numeric' });
};

export const SessionDot = ({ state }) => {
  const info = agentStateInfo(state);
  return <span className={`h-2 w-2 flex-shrink-0 rounded-full ${DOT[info.tone] || DOT.gray} ${info.pulse ? 'animate-pulse' : ''}`} aria-hidden />;
};

const SessionPicker = ({ sessions, session, onFollow, onNew }) => {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) setOpen(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  return (
    <div className="relative min-w-0" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex max-w-full items-center gap-1.5 rounded-md px-2 py-1 text-sm font-semibold text-neutral-900 hover:bg-neutral-100 dark:text-neutral-100 dark:hover:bg-neutral-800"
        aria-haspopup="menu"
        aria-expanded={open}
        title="Sessions of this assessment"
      >
        <span className="truncate">{session ? session.title || `Session ${session.id.slice(0, 8)}` : 'No session yet'}</span>
        <ChevronDown className="h-3.5 w-3.5 flex-shrink-0 text-neutral-500" aria-hidden />
      </button>
      {open && (
        <div role="menu" aria-label="Sessions of this assessment" className="absolute left-0 top-full z-50 mt-1 w-80 rounded-lg border border-neutral-200 bg-white p-1 shadow-xl dark:border-neutral-700 dark:bg-neutral-800">
          <div className="px-2.5 pb-1 pt-1.5 text-[10px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Sessions</div>
          {sessions.length === 0 && <p className="px-2.5 py-2 text-xs text-neutral-500 dark:text-neutral-400">None yet.</p>}
          {sessions.map((s) => {
            const state = sessionState(s);
            const n = s.numbers || {};
            const workers = (s.workers || []).filter((w) => w.status === 'running').length;
            return (
              <button
                key={s.id}
                type="button"
                role="menuitemradio"
                aria-checked={session?.id === s.id}
                onClick={() => {
                  setOpen(false);
                  onFollow(s.id);
                }}
                className={`flex w-full items-start gap-2 rounded-md px-2.5 py-1.5 text-left hover:bg-neutral-100 dark:hover:bg-neutral-700 ${session?.id === s.id ? 'bg-primary-50 dark:bg-primary-950/40' : ''}`}
              >
                <span className="mt-1.5"><SessionDot state={state} /></span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-xs font-medium text-neutral-900 dark:text-neutral-100">{s.title || `Session ${s.id.slice(0, 8)}`}</span>
                  <span className="block truncate text-[11px] text-neutral-500 dark:text-neutral-400">
                    {agentStateInfo(state).label}
                    {s.kind === 'free' ? ' · free' : ''}
                    {workers ? ` · ${workers} worker${workers === 1 ? '' : 's'}` : ''}
                    {n.waiting_approval ? ` · ${n.waiting_approval} waiting` : ''}
                    {` · since ${since(s.started_at)}`}
                  </span>
                </span>
              </button>
            );
          })}
          <div className="my-1 h-px bg-neutral-200 dark:bg-neutral-700" role="separator" />
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setOpen(false);
              onNew();
            }}
            className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs font-medium text-primary-700 hover:bg-neutral-100 dark:text-primary-400 dark:hover:bg-neutral-700"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden />New session…
          </button>
        </div>
      )}
    </div>
  );
};

const HEADER_BUTTON = 'inline-flex h-7 w-7 flex-shrink-0 items-center justify-center rounded-md text-neutral-500 hover:bg-neutral-100 hover:text-neutral-800 disabled:cursor-not-allowed disabled:opacity-40 dark:text-neutral-400 dark:hover:bg-neutral-800 dark:hover:text-neutral-100';

const AgentPanel = ({
  assessmentId, agent, followedId, onFollow, onClose, onNewSession, onShowTab,
}) => {
  const { events, status, statusAvailable, pending, commandSettings } = agent;
  const sessions = useMemo(() => status?.sessions || [], [status]);
  const session = sessions.find((s) => s.id === followedId) || null;
  const [actionError, setActionError] = useState(null);
  const [busy, setBusy] = useState(null);

  const items = useMemo(() => (followedId ? buildThread(events, followedId) : []), [events, followedId]);
  // Approvals are matched against every session's calls: a request lands under its own call.
  const allCalls = useMemo(() => flattenCalls(buildThread(events)), [events]);
  const approvals = useMemo(() => matchApprovals(allCalls, pending), [allCalls, pending]);
  const waitingHere = useMemo(
    () => flattenCalls(items).some((c) => approvals.byTool.get(c.toolUseId)?.status === 'pending'),
    [items, approvals],
  );
  const state = statusAvailable === false ? 'unavailable' : sessionState(session, { waitingApproval: waitingHere });
  const workers = useMemo(
    () => (followedId ? mergeWorkers(workersFromEvents(events, followedId), session?.workers) : []),
    [events, followedId, session?.workers],
  );
  const workersByTool = useMemo(
    () => new Map(workers.filter((w) => w.toolUseId).map((w) => [w.toolUseId, w])),
    [workers],
  );
  const comp = composerMode({ state, viewingId: followedId, currentId: followedId, budget: status?.budget });
  const optimistic = agent.optimistic.filter((o) => (o.sessionId ? o.sessionId === followedId : !session));

  const run = async (name, fn) => {
    setBusy(name);
    setActionError(null);
    try {
      await fn();
    } catch (e) {
      setActionError(e.message);
    } finally {
      setBusy(null);
    }
  };

  const onSend = async (text) => {
    if (comp.mode === 'start') {
      const sid = await agent.send(text, { mode: 'start', approvalMode: 'settings' });
      if (sid) onFollow(sid);
      return;
    }
    await agent.send(text, { mode: 'message', sessionId: followedId });
  };

  const focusWorker = (toolUseId) => {
    const el = document.getElementById(`worker-${toolUseId}`);
    if (!el) return;
    el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    el.classList.add('ring-2', 'ring-primary-300', 'dark:ring-primary-700');
    window.setTimeout(() => el.classList.remove('ring-2', 'ring-primary-300', 'dark:ring-primary-700'), 1600);
  };

  const loading = agent.phase === 'loading';
  const disabledNote = {
    unavailable: 'The agent console needs a newer AIDA backend.',
    terminal: 'The terminal holds this session (aida run). Take it back to write here.',
    budget: <>Budget reached. Raise it in <Link to="/settings?tab=ai" className="underline underline-offset-2">Settings › AI</Link> to go on.</>,
  }[comp.reason] || null;

  const empty = loading ? (
    <div className="flex items-center justify-center gap-2 py-16 text-sm text-neutral-500 dark:text-neutral-400">
      <Loader2 className="h-4 w-4 animate-spin" aria-hidden />Loading the agent’s events…
    </div>
  ) : (
    <div className="mx-auto mt-8 max-w-xs px-4 text-center">
      <Bot className="mx-auto h-7 w-7 text-neutral-300 dark:text-neutral-600" aria-hidden />
      <h2 className="mt-2 text-sm font-semibold text-neutral-900 dark:text-neutral-100">{session ? 'Nothing here yet' : 'No agent session yet'}</h2>
      <p className="mt-1 text-xs text-neutral-500 dark:text-neutral-400">
        Tell the agent what to test below. It works in this assessment’s container, and its commands follow your approval settings.
      </p>
    </div>
  );

  const banner = (agent.statusError || agent.eventsError || agent.error || actionError) ? (
    <div className="flex flex-wrap items-center gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 dark:border-red-900/60 dark:bg-red-950/30 dark:text-red-300">
      <AlertTriangle className="h-3.5 w-3.5" aria-hidden />
      <span className="min-w-0 flex-1">{actionError || agent.error || agent.statusError || agent.eventsError}</span>
      {actionError
        ? <button type="button" onClick={() => setActionError(null)} className="font-medium underline-offset-2 hover:underline">Dismiss</button>
        : <button type="button" onClick={agent.reload} className="font-medium underline-offset-2 hover:underline">Retry</button>}
    </div>
  ) : null;

  return (
    <aside aria-label="Agent" className="flex h-full min-h-0 flex-col border-l border-neutral-200 bg-white dark:border-neutral-700 dark:bg-neutral-900">
      <header className="flex items-center gap-1 border-b border-neutral-200 px-2 py-2 dark:border-neutral-700">
        <Bot className="ml-1 h-4 w-4 flex-shrink-0 text-primary-600 dark:text-primary-400" aria-hidden />
        <SessionPicker sessions={sessions} session={session} onFollow={onFollow} onNew={onNewSession} />
        {session && <AgentStatusPill state={state} />}
        <span className="flex-1" />
        {state === 'held_by_terminal' && (
          <button type="button" className={HEADER_BUTTON} onClick={() => run('takeback', () => agent.releaseSessionTerminal(followedId))} disabled={busy !== null} title="Take the session back from the terminal" aria-label="Take the session back from the terminal">
            <RotateCcw className="h-3.5 w-3.5" aria-hidden />
          </button>
        )}
        <button type="button" className={HEADER_BUTTON} onClick={() => run('pause', () => agent.interruptSession(followedId))} disabled={!isActiveState(state) || busy !== null} title="Pause: stop the current step; your next message resumes it" aria-label="Pause the session">
          <Pause className="h-3.5 w-3.5" aria-hidden />
        </button>
        <Link to={`/assessments/${assessmentId}/agent${followedId ? `?session=${encodeURIComponent(followedId)}` : ''}`} className={HEADER_BUTTON} title="Open the agent full screen" aria-label="Open the agent full screen">
          <Maximize2 className="h-3.5 w-3.5" aria-hidden />
        </Link>
        <button type="button" className={HEADER_BUTTON} onClick={onClose} title="Close the panel (⌘J)" aria-label="Close the agent panel">
          <X className="h-4 w-4" aria-hidden />
        </button>
      </header>

      {session && (
        <MetricsStrip
          session={session}
          budget={status?.budget}
          onShowCommands={onShowTab ? () => onShowTab('commands') : undefined}
          onShowFindings={onShowTab ? () => onShowTab('findings') : undefined}
        />
      )}
      {session && session.kind !== 'free' && (
        <div className="max-h-56 overflow-y-auto border-b border-neutral-200 dark:border-neutral-700 [&>section]:border-b-0">
          <AgentsSection
            lead={{ state }}
            workers={workers}
            maxWorkers={status?.max_workers ?? null}
            onFocusWorker={focusWorker}
            showBudget={false}
          />
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <AgentThread
          items={statusAvailable === false || loading ? [] : items}
          assessmentId={assessmentId}
          approvals={approvals}
          approvalContext={{
            approvalMode: session?.approval_mode,
            executionMode: commandSettings?.execution_mode,
            timeoutSeconds: commandSettings?.timeout_seconds,
          }}
          onDecide={agent.decide}
          onApprovalExpire={agent.refreshPending}
          optimistic={optimistic}
          banner={banner}
          empty={empty}
          working={state === 'running' || state === 'starting'}
          workersByTool={workersByTool}
        />
        {session && (
          <div className="flex items-center gap-2 border-t border-neutral-200 px-3 py-1.5 text-[11px] text-neutral-500 dark:border-neutral-700 dark:text-neutral-400">
            <label htmlFor="agent-panel-approvals">Approvals</label>
            <select
              id="agent-panel-approvals"
              value={session.approval_mode || 'settings'}
              disabled={busy !== null || state === 'held_by_terminal' || state === 'ended'}
              onChange={(e) => run('approval', () => agent.patchSession(followedId, { approval_mode: e.target.value }))}
              className="rounded border border-neutral-200 bg-white py-0.5 pl-1.5 pr-6 text-[11px] text-neutral-800 dark:border-neutral-700 dark:bg-neutral-800 dark:text-neutral-100"
            >
              <option value="settings">Command settings</option>
              <option value="ask_all">Ask for everything</option>
            </select>
          </div>
        )}
        <AgentComposer
          mode={agent.phase === 'ready' ? comp.mode : null}
          running={isActiveState(state)}
          disabledNote={agent.phase === 'failed' ? 'The console could not load. Retry above.' : loading ? null : disabledNote}
          onSend={onSend}
        />
      </div>
    </aside>
  );
};

export default AgentPanel;
