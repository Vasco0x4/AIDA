import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { BudgetBar } from '../agent/AgentRail';
import { SessionMenu, WorkerMenu } from '../agent/AgentMenus';
import { SessionDot } from '../agent/AgentPanel';
import TerminalLaunch from '../agent/TerminalLaunch';
import { useHostLaunch } from '../../hooks/useHostLaunch';
import { AlertTriangle, Bot, Container, Plus, RotateCcw, Terminal, X } from '../icons';
import {
  activityFromEvents, buildThread, flattenCalls, formatDuration, mergeWorkers, parseServerDate,
  sessionOfEvents, workersFromEvents,
} from '../../utils/agentEvents';
import { matchApprovals } from '../../utils/agentApproval';
import { agentStateInfo, isActiveState, sessionState, takesAPlace } from '../../utils/agentStatus';
import agentService from '../../services/agentService';

/**
 * The Agents tab of an assessment: its container, its sessions (each with
 * its lead and the workers it launched, one per mission), what waits for
 * you, and what the agents did lately. The agent panel (⌘J) is where you
 * talk to one session; here you see them all and act on each.
 */

const money = (v) => {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
};
const when = (at) => {
  const d = parseServerDate(at);
  if (!d) return '';
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
};
const WORKER_DOT = {
  running: 'bg-emerald-500 animate-pulse', completed: 'bg-neutral-400 dark:bg-neutral-500',
  failed: 'bg-red-500', stopped: 'bg-amber-500',
};
const WORKER_LABEL = { running: 'running', completed: 'done', failed: 'failed', stopped: 'stopped' };
const ACTIVITY_DOT = {
  session: 'bg-sky-500', launch: 'bg-primary-500', 'worker-done': 'bg-neutral-400', 'worker-failed': 'bg-red-500',
  card: 'bg-orange-500', approval: 'bg-amber-500', ended: 'bg-neutral-400', error: 'bg-red-500', terminal: 'bg-violet-500',
};
const CARD = 'rounded-lg border border-neutral-200 bg-white dark:border-neutral-700 dark:bg-neutral-800';
const BUTTON = 'inline-flex items-center gap-1.5 rounded-md border border-neutral-200 bg-white px-2.5 py-1 text-xs font-medium text-neutral-700 hover:bg-neutral-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-neutral-600 dark:bg-neutral-800 dark:text-neutral-200 dark:hover:bg-neutral-700';

/** A session's thread as Markdown, to keep or send. */
function transcript(events, session) {
  const lines = [`# ${session.title || `Session ${session.id}`}`, '', `- Session: ${session.id}`,
    `- Kind: ${session.kind || 'pentest'}`, `- Started: ${session.started_at || ''}`, ''];
  const walk = (items, depth) => {
    for (const it of items) {
      const pad = '  '.repeat(depth);
      if (it.kind === 'user') lines.push(`${pad}**${depth ? 'Brief' : 'You'}:** ${it.text || ''}`, '');
      else if (it.kind === 'text') lines.push(`${pad}${it.text || ''}`, '');
      else if (it.kind === 'card') lines.push(`${pad}- Recorded ${it.cardType || 'a card'}: ${it.title}${it.severity ? ` (${it.severity})` : ''}`);
      else if (it.kind === 'tool') {
        lines.push(`${pad}- \`${String(it.command || it.name || 'tool').split('\n')[0]}\` (${it.status || 'done'})`);
        if (it.children?.length) walk(it.children, depth + 1);
      } else if (it.kind === 'error') lines.push(`${pad}> Error: ${it.message || it.code || ''}`, '');
    }
  };
  walk(buildThread(events, session.id), 0);
  return lines.join('\n');
}

function download(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** "Continue in a terminal" for one session: the helper opens `aida run --session`. */
const TerminalDialog = ({ assessmentName, session, onClose }) => {
  const host = useHostLaunch(assessmentName, true, session.id);
  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center bg-black/40 p-4 pt-[12vh]" role="presentation" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div role="dialog" aria-modal="true" aria-labelledby="terminal-dialog-title" className="w-full max-w-md rounded-xl border border-neutral-200 bg-white p-5 shadow-2xl dark:border-neutral-700 dark:bg-neutral-900">
        <div className="flex items-start gap-2">
          <h2 id="terminal-dialog-title" className="min-w-0 flex-1 text-sm font-semibold text-neutral-900 dark:text-neutral-100">
            Continue “{session.title || session.id.slice(0, 8)}” in a terminal
          </h2>
          <button type="button" onClick={onClose} className="rounded-md p-1 text-neutral-500 hover:bg-neutral-100 dark:hover:bg-neutral-800" aria-label="Close"><X className="h-4 w-4" aria-hidden /></button>
        </div>
        <p className="mb-3 mt-1 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
          Claude Code in a terminal (<code className="font-mono">aida run --session</code>), in the same container. The terminal takes this session; the others keep running.
        </p>
        <TerminalLaunch host={host} />
      </div>
    </div>
  );
};

const SessionCard = ({
  session, agent, assessmentId, workers, pendingByWorker, onFollow, onFork, onTerminal, onShowCommands,
}) => {
  const state = sessionState(session);
  const n = session.numbers || {};
  const [confirmStop, setConfirmStop] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(session.title || '');
  const [relaunchFor, setRelaunchFor] = useState(null);
  const [brief, setBrief] = useState('');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const run = async (fn) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  const name = session.title || `Session ${session.id.slice(0, 8)}`;
  const archived = Boolean(session.archived_at);
  const held = state === 'held_by_terminal';

  const actions = {
    open: archived ? null : () => onFollow(session.id),
    fullScreen: () => { window.location.assign(`/assessments/${assessmentId}/agent?session=${encodeURIComponent(session.id)}`); },
    terminal: archived || held ? null : () => onTerminal(session),
    pause: isActiveState(state) ? () => run(() => agent.interruptSession(session.id)) : null,
    stop: state !== 'ended' && !held ? () => setConfirmStop(true) : null,
    fork: () => onFork(session.id),
    rename: () => {
      setTitle(session.title || '');
      setRenaming(true);
    },
    exportTranscript: () => download(`${name.replace(/[^\w.-]+/g, '_').slice(0, 60)}.md`, transcript(agent.events, session)),
    archive: () => run(() => agent.patchSession(session.id, { archived: !archived })),
    archiveDisabled: !archived && takesAPlace(state),
  };
  const why = {
    terminal: held ? 'The terminal already holds it' : undefined,
    pause: 'Only while it runs',
    stop: held ? 'Take it back from the terminal first' : 'Already stopped',
    archive: 'Stop it before archiving it',
  };

  return (
    <div id={`session-${session.id}`} className={`${CARD} ${state === 'waiting_approval' ? 'border-amber-300 dark:border-amber-800' : ''} ${archived ? 'opacity-70' : ''}`}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2">
        <SessionDot state={state} />
        <div className="min-w-0 flex-1">
          {renaming ? (
            <form
              className="flex items-center gap-1"
              onSubmit={(e) => {
                e.preventDefault();
                if (title.trim()) run(async () => { await agent.patchSession(session.id, { title: title.trim() }); setRenaming(false); });
              }}
            >
              <label htmlFor={`rename-${session.id}`} className="sr-only">Session name</label>
              <input id={`rename-${session.id}`} value={title} onChange={(e) => setTitle(e.target.value)} maxLength={200} autoFocus
                className="min-w-0 flex-1 rounded border border-neutral-300 bg-white px-2 py-0.5 text-sm dark:border-neutral-600 dark:bg-neutral-900 dark:text-neutral-100" />
              <button type="submit" disabled={busy || !title.trim()} className={BUTTON}>Save</button>
              <button type="button" onClick={() => setRenaming(false)} className={BUTTON}>Cancel</button>
            </form>
          ) : (
            <span className="block truncate text-sm font-semibold text-neutral-900 dark:text-neutral-100">{name}</span>
          )}
          <span className="block truncate text-[11px] text-neutral-500 dark:text-neutral-400">
            {agentStateInfo(state).label}
            {` · ${session.kind === 'free' ? 'Free' : 'Pentest'}`}
            {session.forked_from ? ' · a copy' : ''}
            {` · since ${when(session.started_at)}`}
          </span>
        </div>
        <span className="flex-shrink-0 text-[11px] tabular-nums text-neutral-500 dark:text-neutral-400">
          {n.context ? `ctx ${Math.round(n.context.percent)}% · ` : ''}
          {`${n.commands || 0} cmd`}
          {n.waiting_approval ? <span className="font-medium text-amber-700 dark:text-amber-400">{` · ${n.waiting_approval} waiting`}</span> : ''}
          {` · ${n.findings || 0} finding${n.findings === 1 ? '' : 's'} · ${money(n.cost_usd)}`}
        </span>
        {!archived && <button type="button" onClick={() => onFollow(session.id)} className={BUTTON}>Open</button>}
        <SessionMenu session={session} actions={actions} why={why} />
      </div>

      {confirmStop && (
        <div className="flex flex-wrap items-center gap-2 border-t border-neutral-100 bg-red-50 px-3 py-2 text-xs text-red-800 dark:border-neutral-700 dark:bg-red-950/30 dark:text-red-200">
          <span className="min-w-0 flex-1">Stop “{name}”? Its process ends and its token is revoked; a later message resumes it.</span>
          <button type="button" disabled={busy} onClick={() => run(async () => { await agent.stopSession(session.id); setConfirmStop(false); })} className="rounded-md bg-red-600 px-2.5 py-1 font-medium text-white hover:bg-red-700 disabled:opacity-50">Stop</button>
          <button type="button" onClick={() => setConfirmStop(false)} className={BUTTON}>Cancel</button>
        </div>
      )}

      {session.kind !== 'free' && workers.length > 0 && (
        <ul className="border-t border-neutral-100 dark:border-neutral-700">
          {workers.map((w) => {
            const waiting = pendingByWorker.get(w.toolUseId) || null;
            const stoppable = w.status === 'running' && w.taskId;
            return (
              <li key={w.key} className="border-b border-neutral-100 last:border-b-0 dark:border-neutral-700/60">
                <div className={`flex flex-wrap items-center gap-x-2 gap-y-1 py-1.5 pl-8 pr-3 text-xs ${waiting ? 'bg-amber-50 dark:bg-amber-950/20' : ''}`}>
                  <span className={`h-1.5 w-1.5 flex-shrink-0 rounded-full ${WORKER_DOT[w.status] || WORKER_DOT.running}`} aria-hidden />
                  <span className="min-w-0 flex-1 truncate font-medium text-neutral-800 dark:text-neutral-100" title={w.summary || w.activity || undefined}>{w.mission}</span>
                  <span className="flex-shrink-0 tabular-nums text-[11px] text-neutral-500 dark:text-neutral-400">
                    {waiting ? <span className="font-medium text-amber-700 dark:text-amber-400">waits for you</span> : WORKER_LABEL[w.status] || w.status}
                    {w.context ? ` · ctx ${Math.round(w.context.percent)}%` : ''}
                    {` · ${w.commands || 0} cmd`}
                    {w.findings ? ` · ${w.findings} finding${w.findings === 1 ? '' : 's'}` : ''}
                    {w.durationMs ? ` · ${formatDuration(w.durationMs)}` : ''}
                    {w.costUsd != null ? ` · ${money(w.costUsd)}` : ''}
                  </span>
                  <WorkerMenu
                    worker={w}
                    actions={{
                      show: () => onFollow(session.id, w.toolUseId),
                      approve: waiting ? () => run(() => agent.decide(waiting.id, true)) : null,
                      commands: onShowCommands,
                      relaunch: !archived && !held ? () => {
                        setBrief('');
                        setRelaunchFor(w.key);
                      } : null,
                      stop: stoppable ? () => run(() => agent.stopWorker(session.id, w.taskId)) : null,
                    }}
                    why={{ stop: w.status !== 'running' ? 'It no longer runs' : 'Not identified yet: wait a few seconds' }}
                  />
                </div>
                {relaunchFor === w.key && (
                  <form
                    className="flex items-center gap-1 px-8 pb-2"
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (!brief.trim()) return;
                      run(async () => {
                        await agent.send(`Relaunch the worker “${w.mission}” with this brief: ${brief.trim()}`, { mode: 'message', sessionId: session.id });
                        setRelaunchFor(null);
                      });
                    }}
                  >
                    <label htmlFor={`brief-${w.key}`} className="sr-only">New brief for {w.mission}</label>
                    <input id={`brief-${w.key}`} value={brief} onChange={(e) => setBrief(e.target.value)} autoFocus placeholder="The new brief (sent to the lead)"
                      className="min-w-0 flex-1 rounded border border-neutral-300 bg-white px-2 py-1 text-xs dark:border-neutral-600 dark:bg-neutral-900 dark:text-neutral-100" />
                    <button type="submit" disabled={busy || !brief.trim()} className={BUTTON}>Send</button>
                    <button type="button" onClick={() => setRelaunchFor(null)} className={BUTTON}>Cancel</button>
                  </form>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {error && (
        <p className="flex items-center gap-1.5 border-t border-neutral-100 px-3 py-1.5 text-xs text-red-700 dark:border-neutral-700 dark:text-red-300">
          <AlertTriangle className="h-3.5 w-3.5" aria-hidden />{error}
        </p>
      )}
    </div>
  );
};

const AgentsTab = ({
  assessmentId, assessmentName, agent, onFollow, onNewSession, onFork, onShowCommands,
}) => {
  const { status, statusAvailable, pending, events } = agent;
  const sessions = useMemo(() => status?.sessions || [], [status]);
  const [terminalFor, setTerminalFor] = useState(null);
  const [showArchived, setShowArchived] = useState(false);
  const [archived, setArchived] = useState(null);
  const [archivedError, setArchivedError] = useState(null);
  const [recreating, setRecreating] = useState(false);
  const [recreateError, setRecreateError] = useState(null);

  useEffect(() => {
    if (!showArchived) return undefined;
    let cancelled = false;
    agentService.listAgentSessions(assessmentId, { archived: true })
      .then((r) => !cancelled && setArchived((r.sessions || []).filter((s) => s.archived_at)))
      .catch((e) => !cancelled && setArchivedError(agentService.agentErrorMessage(e)));
    return () => {
      cancelled = true;
    };
  }, [showArchived, assessmentId, status]);

  // Workers per session: the events' view, completed by the backend's numbers.
  const workersBySession = useMemo(() => {
    const out = new Map();
    for (const s of [...sessions, ...(archived || [])]) {
      out.set(s.id, mergeWorkers(workersFromEvents(events, s.id), s.workers));
    }
    return out;
  }, [sessions, archived, events]);

  // Pending approvals, with the session (and worker) that asked.
  const calls = useMemo(() => flattenCalls(buildThread(events)), [events]);
  const approvals = useMemo(() => matchApprovals(calls, pending), [calls, pending]);
  const owners = useMemo(() => {
    const sids = sessionOfEvents(events);
    const session = new Map(); // a call's tool_use_id -> session id
    const parent = new Map(); // a worker's call -> the worker's launch
    events.forEach((e, i) => {
      if (e.type !== 'message.assistant') return;
      for (const b of e.data?.blocks || []) {
        if (b.type !== 'tool_use' || !b.tool_use_id) continue;
        session.set(b.tool_use_id, sids[i]);
        if (e.data.parent_tool_use_id) parent.set(b.tool_use_id, e.data.parent_tool_use_id);
      }
    });
    return { session, parent };
  }, [events]);
  const waiting = useMemo(() => {
    const rows = [];
    for (const [toolUseId, p] of approvals.byTool) {
      if (p.status === 'pending') rows.push({ pending: p, sessionId: owners.session.get(toolUseId) || null, launch: owners.parent.get(toolUseId) || null });
    }
    for (const p of approvals.unmatched) {
      if (p.status === 'pending') rows.push({ pending: p, sessionId: null, launch: null });
    }
    return rows;
  }, [approvals, owners]);
  const pendingByWorker = useMemo(() => new Map(waiting.filter((w) => w.launch).map((w) => [w.launch, w.pending])), [waiting]);

  const titles = useMemo(() => Object.fromEntries([...sessions, ...(archived || [])].map((s) => [s.id, s.title || `Session ${s.id.slice(0, 8)}`])), [sessions, archived]);
  const activity = useMemo(() => activityFromEvents(events, titles, 30), [events, titles]);

  if (statusAvailable === false) {
    return (
      <div className={`${CARD} p-6 text-center text-sm text-neutral-500 dark:text-neutral-400`}>
        This AIDA backend doesn’t serve the agents yet.
      </div>
    );
  }

  const active = sessions.filter((s) => takesAPlace(sessionState(s))).length;
  const maxSessions = status?.max_sessions ?? null;
  const container = agent.container || (status?.container ? { state: status.container } : null);
  const containerName = container?.name || null;
  const recreate = async () => {
    setRecreating(true);
    setRecreateError(null);
    try {
      await agent.recreateContainer();
    } catch (e) {
      setRecreateError(e.message);
    } finally {
      setRecreating(false);
    }
  };
  const decide = async (p, approve) => {
    try {
      await agent.decide(p.id, approve);
    } catch {
      // the card refreshes; its own view shows the error in the panel
    }
  };

  return (
    <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1fr)_22rem]">
      <div className="min-w-0 space-y-4">
        <section aria-labelledby="agents-container" className={`${CARD} flex flex-wrap items-center gap-3 p-3`}>
          <span className="flex h-9 w-9 flex-shrink-0 items-center justify-center rounded-lg bg-primary-50 text-primary-600 dark:bg-primary-950/50 dark:text-primary-400" aria-hidden>
            <Container className="h-4 w-4" />
          </span>
          <div className="min-w-0 flex-1">
            <h2 id="agents-container" className="truncate font-mono text-sm font-semibold text-neutral-900 dark:text-neutral-100">{containerName || 'Agent container'}</h2>
            <p className="truncate text-[11px] text-neutral-500 dark:text-neutral-400">
              {container?.state === 'running' ? 'Running' : container?.state === 'stopped' ? 'Stopped' : 'Created when an agent starts'}
              {status?.agentd === 'connected' ? ' · aida-agentd connected' : status?.agentd ? ' · aida-agentd not connected' : ''}
              {container?.image ? ` · ${container.image}` : ''}
              {' · one container for every session of this assessment'}
            </p>
            {(container?.outdated || container?.update_available) && (
              <p className="mt-0.5 flex items-center gap-1 text-[11px] text-amber-700 dark:text-amber-400">
                <AlertTriangle className="h-3 w-3" aria-hidden />
                {container.outdated ? `Must be recreated before an agent can start: ${container.outdated}.` : 'A newer agent image is available.'}
              </p>
            )}
            {recreateError && <p className="mt-0.5 text-[11px] text-red-600 dark:text-red-400">{recreateError}</p>}
          </div>
          <div className="w-full sm:w-56">
            <BudgetBar budget={status?.budget} policy={agent.policy} />
          </div>
          {(container?.outdated || container?.update_available) && (
            <button type="button" onClick={recreate} disabled={recreating || active > 0} className={BUTTON} title={active > 0 ? 'Stop the running sessions first' : 'Workspace and Claude conversations are kept; tools installed in the container are lost'}>
              <RotateCcw className="h-3.5 w-3.5" aria-hidden />{recreating ? 'Recreating…' : 'Recreate'}
            </button>
          )}
        </section>

        <section aria-labelledby="agents-sessions" className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <h2 id="agents-sessions" className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Sessions</h2>
            <span className="text-xs text-neutral-500 dark:text-neutral-400">
              {maxSessions ? `${active} of ${maxSessions} running at once` : `${active} running`}
              {status?.max_workers ? ` · up to ${status.max_workers} workers at once` : ''}
            </span>
            <span className="flex-1" />
            <button type="button" onClick={() => setShowArchived((v) => !v)} className="text-xs text-neutral-500 hover:text-neutral-800 dark:text-neutral-400 dark:hover:text-neutral-100">
              {showArchived ? 'Hide archived' : 'Show archived'}
            </button>
            <button type="button" onClick={onNewSession} className="inline-flex items-center gap-1.5 rounded-md bg-primary-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-primary-700">
              <Plus className="h-3.5 w-3.5" aria-hidden />New session
            </button>
          </div>
          {sessions.length === 0 && (
            <div className={`${CARD} p-6 text-center`}>
              <Bot className="mx-auto h-7 w-7 text-neutral-300 dark:text-neutral-600" aria-hidden />
              <p className="mt-2 text-sm text-neutral-600 dark:text-neutral-300">No agent session on this assessment yet.</p>
              <p className="mt-1 text-xs text-neutral-500 dark:text-neutral-400">A Pentest session has a lead that splits the work and launches workers, one per target or area.</p>
            </div>
          )}
          {sessions.map((s) => (
            <SessionCard
              key={s.id}
              session={s}
              agent={agent}
              assessmentId={assessmentId}
              workers={workersBySession.get(s.id) || []}
              pendingByWorker={pendingByWorker}
              onFollow={onFollow}
              onFork={onFork}
              onTerminal={setTerminalFor}
              onShowCommands={onShowCommands}
            />
          ))}
          {showArchived && (
            <div className="space-y-2 pt-2">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Archived</h3>
              {archivedError && <p className="text-xs text-red-600 dark:text-red-400">{archivedError}</p>}
              {archived && archived.length === 0 && <p className="text-xs text-neutral-500 dark:text-neutral-400">None.</p>}
              {(archived || []).map((s) => (
                <SessionCard key={s.id} session={s} agent={agent} assessmentId={assessmentId} workers={workersBySession.get(s.id) || []}
                  pendingByWorker={pendingByWorker} onFollow={onFollow} onFork={onFork} onTerminal={setTerminalFor} onShowCommands={onShowCommands} />
              ))}
            </div>
          )}
        </section>
      </div>

      <div className="min-w-0 space-y-4">
        <section aria-labelledby="agents-waiting" className="space-y-2">
          <h2 id="agents-waiting" className="flex items-center gap-2 text-sm font-semibold text-neutral-900 dark:text-neutral-100">
            Waiting for you
            {waiting.length > 0 && <span className="rounded-full bg-amber-500 px-1.5 text-[11px] font-semibold text-white">{waiting.length}</span>}
          </h2>
          {waiting.length === 0 && <p className="text-xs text-neutral-500 dark:text-neutral-400">Nothing waits for your approval.</p>}
          {waiting.map(({ pending: p, sessionId }) => (
            <div key={p.id} className={`${CARD} space-y-2 border-amber-300 p-3 dark:border-amber-800`}>
              <p className="text-[11px] text-neutral-500 dark:text-neutral-400">
                <span className="font-semibold text-amber-700 dark:text-amber-400">Command</span>
                {sessionId && titles[sessionId] ? ` · ${titles[sessionId]}` : ''}
              </p>
              <code className="block whitespace-pre-wrap break-all rounded-md bg-neutral-950 px-2 py-1.5 font-mono text-[11px] text-neutral-100">{p.command}</code>
              <div className="flex flex-wrap gap-1.5">
                <button type="button" onClick={() => decide(p, true)} className="rounded-md bg-primary-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-primary-700">Approve</button>
                <button type="button" onClick={() => decide(p, false)} className={BUTTON}>Reject</button>
                {sessionId && <button type="button" onClick={() => onFollow(sessionId)} className={BUTTON}>Show in the panel</button>}
              </div>
            </div>
          ))}
        </section>

        <section aria-labelledby="agents-activity" className="space-y-2">
          <h2 id="agents-activity" className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Activity</h2>
          {activity.length === 0 ? (
            <p className="text-xs text-neutral-500 dark:text-neutral-400">Nothing yet.</p>
          ) : (
            <ol className={`${CARD} divide-y divide-neutral-100 dark:divide-neutral-700/60`}>
              {activity.map((a) => (
                <li key={a.key} className="flex items-start gap-2 px-3 py-1.5 text-xs">
                  <span className="mt-0.5 w-10 flex-shrink-0 font-mono text-[10px] tabular-nums text-neutral-500 dark:text-neutral-400">{when(a.at)}</span>
                  <span className={`mt-1.5 h-1.5 w-1.5 flex-shrink-0 rounded-full ${ACTIVITY_DOT[a.kind] || 'bg-neutral-400'}`} aria-hidden />
                  <button type="button" onClick={() => a.sessionId && onFollow(a.sessionId)} disabled={!a.sessionId} className="min-w-0 flex-1 text-left text-neutral-700 hover:text-neutral-950 disabled:cursor-default dark:text-neutral-300 dark:hover:text-white">
                    {a.text}
                  </button>
                </li>
              ))}
            </ol>
          )}
          <p className="text-[11px] text-neutral-500 dark:text-neutral-400">
            <Terminal className="mr-1 inline h-3 w-3" aria-hidden />
            A session’s menu continues it in a terminal (<code className="font-mono">aida run --session</code>). <Link to="/settings?tab=ai" className="text-primary-700 hover:underline dark:text-primary-400">Settings › AI</Link> sets how many sessions and workers run at once.
          </p>
        </section>
      </div>

      {terminalFor && <TerminalDialog assessmentName={assessmentName} session={terminalFor} onClose={() => setTerminalFor(null)} />}
    </div>
  );
};

export default AgentsTab;
