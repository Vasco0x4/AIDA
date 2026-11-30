import { useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, Bot, Container, Cpu, GitFork, History, RotateCcw, Shield, Activity } from '../icons';
import { formatDuration, parseServerDate } from '../../utils/agentEvents';

const Section = ({ title, icon: Icon, children, aside = null }) => (
  <section className="border-b border-neutral-200 px-4 py-3.5 last:border-b-0 dark:border-neutral-700">
    <div className="mb-2 flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">
      {Icon && <Icon className="w-3.5 h-3.5" aria-hidden />}
      <span>{title}</span>
      {aside && <span className="ml-auto normal-case tracking-normal font-normal">{aside}</span>}
    </div>
    {children}
  </section>
);

const money = (v) => `$${Number(v || 0).toFixed(2)}`;
const cents = (v) => (v === null || v === undefined ? null : Number(v) < 0.01 ? `$${Number(v).toFixed(4)}` : money(v));
const tokens = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n));

/**
 * Budget, on one line: the gateway's counter (status.budget), else the
 * assessment policy (1a). The tokens it also caps stay in the tooltip.
 */
export const BudgetBar = ({ budget, policy }) => {
  const spent = budget?.spent_usd ?? policy?.spent_usd ?? null;
  const cap = budget?.cap_usd ?? policy?.budget_usd ?? null;
  if (spent === null && cap === null) {
    return <p className="text-[11px] text-neutral-500 dark:text-neutral-400">Budget: no information yet.</p>;
  }
  const pct = cap ? Math.min(100, (Number(spent) / Number(cap)) * 100) : 0;
  const tone = pct >= 100 ? 'bg-red-500' : pct >= 80 ? 'bg-amber-500' : 'bg-emerald-500';
  const capTokens = budget?.cap_tokens ?? policy?.budget_tokens;
  const title = capTokens ? `Token cap for models without a price: ${tokens(capTokens)}` : undefined;
  return (
    <div className="flex items-center gap-2 text-[11px] text-neutral-500 dark:text-neutral-400" title={title}>
      <span className="flex-shrink-0">Budget</span>
      {cap !== null && (
        <div className="h-1 min-w-0 flex-1 overflow-hidden rounded-full bg-neutral-200 dark:bg-neutral-700" role="progressbar" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100} aria-label="Budget spent">
          <div className={`h-full rounded-full ${tone}`} style={{ width: `${Math.max(pct, spent > 0 ? 2 : 0)}%` }} />
        </div>
      )}
      <span className="flex-shrink-0 tabular-nums">
        <span className="font-medium text-neutral-800 dark:text-neutral-100">{money(spent)}</span>
        {cap !== null ? ` / ${money(cap)}` : ''}
      </span>
      <Link to="/settings?tab=ai" className="flex-shrink-0 text-primary-700 hover:underline dark:text-primary-400" aria-label="Change the budget in Settings › AI">Edit</Link>
    </div>
  );
};

const WORKER_STATE = {
  running: { label: 'Running', dot: 'bg-emerald-500 animate-pulse' },
  completed: { label: 'Done', dot: 'bg-neutral-400 dark:bg-neutral-500' },
  failed: { label: 'Failed', dot: 'bg-red-500' },
  stopped: { label: 'Stopped', dot: 'bg-amber-500' },
};

const LEAD_STATE = {
  starting: 'Starting',
  running: 'Working',
  waiting_approval: 'Waiting for you',
  idle: 'Idle',
  interrupted: 'Interrupted',
  budget_reached: 'Budget reached',
  held_by_terminal: 'In the terminal',
  ended: 'Ended',
  error: 'Error',
};

/** One worker: its mission, state, and what it did so far. */
const WorkerRow = ({ worker, onFocus }) => {
  const s = WORKER_STATE[worker.status] || WORKER_STATE.running;
  const metrics = [
    worker.context ? `ctx ${Math.round(worker.context.percent)}%` : null,
    worker.toolUses ? `${worker.toolUses} tool${worker.toolUses === 1 ? '' : 's'}` : null,
    worker.commands ? `${worker.commands} cmd${worker.commands === 1 ? '' : 's'}` : null,
    worker.findings ? `${worker.findings} finding${worker.findings === 1 ? '' : 's'}` : null,
    worker.totalTokens ? `${tokens(worker.totalTokens)} tok` : null,
    worker.durationMs ? formatDuration(worker.durationMs) : null,
    cents(worker.costUsd),
  ].filter(Boolean);
  const note = worker.status === 'running' ? worker.activity : worker.summary;
  return (
    <li>
      <button
        type="button"
        onClick={() => onFocus?.(worker.toolUseId)}
        disabled={!worker.toolUseId || !onFocus}
        className="block w-full rounded-md px-2 py-1.5 text-left hover:bg-neutral-50 disabled:cursor-default disabled:hover:bg-transparent dark:hover:bg-neutral-800/70"
        title={worker.toolUseId ? 'Show this worker in the thread' : undefined}
      >
        <span className="flex items-center gap-1.5">
          <span className={`h-1.5 w-1.5 flex-shrink-0 rounded-full ${s.dot}`} aria-hidden />
          <span className="min-w-0 flex-1 truncate text-xs font-medium text-neutral-800 dark:text-neutral-100">{worker.mission}</span>
          {worker.waitingApproval > 0 ? (
            <span className="flex-shrink-0 rounded bg-amber-100 px-1 text-[10px] font-medium text-amber-800 dark:bg-amber-900/50 dark:text-amber-300">Waiting</span>
          ) : (
            <span className="flex-shrink-0 text-[10px] text-neutral-500 dark:text-neutral-400">{s.label}</span>
          )}
        </span>
        {metrics.length > 0 && (
          <span className="mt-0.5 block truncate pl-3 text-[11px] tabular-nums text-neutral-500 dark:text-neutral-400">{metrics.join(' · ')}</span>
        )}
        {note && <span className="mt-0.5 block truncate pl-3 text-[11px] italic text-neutral-400 dark:text-neutral-500" title={note}>{note}</span>}
      </button>
    </li>
  );
};

/**
 * The agents of the session: the lead, then one line per worker it launched
 * (one per mission: an API, a host, the authentication flow...).
 */
export const AgentsSection = ({ lead, workers, maxWorkers, onFocusWorker, budget, policy, showBudget = true }) => {
  const running = workers.filter((w) => w.status === 'running').length;
  return (
    <Section title="Agents" icon={GitFork} aside={maxWorkers ? `${running}/${maxWorkers} in parallel` : null}>
      <ul className="space-y-0.5">
        <li className="flex items-center gap-1.5 px-2 py-1">
          <Bot className="h-3.5 w-3.5 flex-shrink-0 text-neutral-500 dark:text-neutral-400" aria-hidden />
          <span className="text-xs font-medium text-neutral-800 dark:text-neutral-100">Lead</span>
          <span className="min-w-0 flex-1 truncate text-[11px] text-neutral-500 dark:text-neutral-400">
            {lead?.state ? LEAD_STATE[lead.state] || lead.state : 'Not started'}
            {workers.length > 0 ? ` · ${workers.length} worker${workers.length === 1 ? '' : 's'}` : ''}
          </span>
        </li>
        {workers.map((w) => <WorkerRow key={w.key} worker={w} onFocus={onFocusWorker} />)}
      </ul>
      {workers.length === 0 && (
        <p className="mt-1 px-2 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
          The lead launches one worker per mission (an API, a host, the authentication flow…) and runs them in parallel.
        </p>
      )}
      {showBudget && (
        <div className="mt-2.5 px-2">
          <BudgetBar budget={budget} policy={policy} />
        </div>
      )}
    </Section>
  );
};

const CONTAINER_STATE = {
  running: { label: 'Running', dot: 'bg-emerald-500' },
  stopped: { label: 'Stopped', dot: 'bg-neutral-400' },
  absent: { label: 'Not created yet', dot: 'bg-neutral-300 dark:bg-neutral-600' },
};
// The container template of each sandbox version (aida.py, phase 0): what
// any process inside can hold.
const SANDBOX_PROFILE = { 2: 'NET_RAW only · 4 GB' };

const COMMAND_MODE = {
  open: 'Open: nothing is asked',
  filter: 'Filter',
  closed: 'Closed: every command is asked',
};

const ApprovalChoice = ({ value, checked, onChange, title, detail, disabled }) => (
  <label className={`flex cursor-pointer items-start gap-2 rounded-md border px-2.5 py-2 text-xs ${checked ? 'border-primary-300 bg-primary-50 dark:border-primary-800 dark:bg-primary-950' : 'border-neutral-200 hover:bg-neutral-50 dark:border-neutral-700 dark:hover:bg-neutral-800'} ${disabled ? 'cursor-not-allowed opacity-60' : ''}`}>
    <input type="radio" name="approval-mode" value={value} checked={checked} onChange={() => onChange(value)} disabled={disabled} className="mt-0.5 border-neutral-300 text-primary-600 focus:ring-primary-500 dark:border-neutral-600 dark:bg-neutral-800" />
    <span className="min-w-0">
      <span className="block font-medium text-neutral-800 dark:text-neutral-100">{title}</span>
      {detail && <span className="block text-neutral-500 dark:text-neutral-400">{detail}</span>}
    </span>
  </label>
);

/**
 * A container the web agent can't use as is (made by the older `aida run`,
 * key revoked...), or one with a newer agent image: aida-runner replaces it,
 * keeping the workspace and the Claude volume.
 */
const RecreateContainer = ({ container, onRecreate, disabled }) => {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const recreate = async () => {
    setBusy(true);
    setError(null);
    try {
      await onRecreate();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="pt-1 text-[11px]">
      {container.outdated ? (
        <p className="flex items-start gap-1 text-amber-700 dark:text-amber-400">
          <AlertTriangle className="mt-px w-3 h-3 flex-shrink-0" aria-hidden />
          <span>Must be recreated before the agent can start: {container.outdated}.</span>
        </p>
      ) : (
        <p className="text-neutral-500 dark:text-neutral-400">A newer agent image is available.</p>
      )}
      {onRecreate && (
        <button
          type="button"
          onClick={recreate}
          disabled={busy || disabled}
          title="Workspace and Claude conversations are kept; tools installed in the container are lost"
          className="mt-1 inline-flex items-center gap-1 text-primary-700 hover:underline disabled:cursor-not-allowed disabled:text-neutral-400 disabled:no-underline dark:text-primary-400"
        >
          <RotateCcw className="w-3 h-3" aria-hidden />
          {busy ? 'Recreating…' : 'Recreate container'}
        </button>
      )}
      {error && <p className="mt-1 text-red-600 dark:text-red-400">{error}</p>}
    </div>
  );
};

const sessionWhen = (at) => {
  const d = parseServerDate(at);
  return d ? d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
};

/**
 * The console's right panel: the agents (lead and workers, with the budget
 * on one line), model, approvals, activity, container and earlier sessions.
 */
const AgentRail = ({
  lead = null,
  workers = [],
  maxWorkers = null,
  onFocusWorker = null,
  models,
  model,
  onModelChange,
  modelNote,
  modelError,
  approvalMode,
  onApprovalModeChange,
  commandSettings,
  budget,
  policy,
  stats,
  container,
  containerAvailable,
  onRecreateContainer,
  agentd,
  sessions,
  viewingId,
  currentId,
  onView,
  onResume,
  canResume,
  disabled,
}) => {
  const keywords = commandSettings?.filter_keywords || [];
  const mode = commandSettings?.execution_mode;
  const settingsDetail = mode === 'filter'
    ? `Filter · ${keywords.length} keyword${keywords.length === 1 ? '' : 's'}`
    : COMMAND_MODE[mode] || 'From the Commands page';
  const cState = CONTAINER_STATE[container?.state] || null;
  const profile = container?.sandbox ? SANDBOX_PROFILE[container.sandbox] || `Sandbox v${container.sandbox}` : null;

  return (
    <div className="text-sm">
      <AgentsSection lead={lead} workers={workers} maxWorkers={maxWorkers} onFocusWorker={onFocusWorker} budget={budget} policy={policy} />

      <Section title="Model" icon={Cpu}>
        {models.length ? (
          <select
            value={model || ''}
            onChange={(e) => onModelChange(e.target.value)}
            disabled={disabled}
            className="w-full rounded-md border border-neutral-300 bg-white px-2.5 py-1.5 font-mono text-xs text-neutral-900 focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-100 dark:focus:ring-primary-900 disabled:opacity-60 dark:border-neutral-600 dark:bg-neutral-900 dark:text-neutral-100"
            aria-label="Model"
          >
            {!models.includes(model) && model && <option value={model}>{model}</option>}
            {models.map((m) => <option key={m} value={m}>{m}</option>)}
          </select>
        ) : (
          <p className="text-xs text-neutral-500 dark:text-neutral-400">
            No model allowed yet. Pick a provider in <Link to="/settings?tab=ai" className="text-primary-700 hover:underline dark:text-primary-400">Settings › AI</Link>.
          </p>
        )}
        {modelError ? (
          <p className="mt-1 text-[11px] text-red-600 dark:text-red-400">{modelError}</p>
        ) : modelNote && models.length ? (
          <p className="mt-1 text-[11px] text-neutral-500 dark:text-neutral-400">{modelNote}</p>
        ) : null}
      </Section>

      <Section title="Approvals" icon={Shield}>
        <div className="space-y-1.5">
          <ApprovalChoice value="settings" checked={approvalMode !== 'ask_all'} onChange={onApprovalModeChange} title="Command settings" detail={settingsDetail} disabled={disabled} />
          <ApprovalChoice value="ask_all" checked={approvalMode === 'ask_all'} onChange={onApprovalModeChange} title="Ask for everything" detail="Every command of the agent waits for you" disabled={disabled} />
        </div>
        {approvalMode !== 'ask_all' && mode === 'open' && (
          <p className="mt-1.5 flex items-start gap-1 text-[11px] text-amber-700 dark:text-amber-400">
            <AlertTriangle className="mt-px w-3 h-3 flex-shrink-0" aria-hidden />
            Commands run without asking with these settings.
          </p>
        )}
        <Link to="/commands?tab=approval" className="mt-1.5 inline-block text-[11px] text-primary-700 hover:underline dark:text-primary-400">Edit command settings</Link>
      </Section>

      <Section title="Activity" icon={Activity} aside={viewingId && currentId && viewingId !== currentId ? 'earlier session' : 'this session'}>
        <dl className="grid grid-cols-3 gap-2 text-center">
          {[['Turns', stats.turns], ['Commands', stats.commands], ['Findings', stats.findings]].map(([label, value]) => (
            <div key={label} className="rounded-md bg-neutral-50 py-1.5 dark:bg-neutral-900">
              <dd className="text-base font-semibold tabular-nums text-neutral-900 dark:text-neutral-100">{value}</dd>
              <dt className="text-[10px] text-neutral-500 dark:text-neutral-400">{label === 'Findings' ? 'Findings added' : label}</dt>
            </div>
          ))}
        </dl>
      </Section>

      <Section title="Container" icon={Container}>
        {containerAvailable === false && !container ? (
          <p className="text-xs text-neutral-500 dark:text-neutral-400">Not available yet on this AIDA.</p>
        ) : container ? (
          <div className="space-y-1">
            {container.name && <div className="truncate font-mono text-xs text-neutral-800 dark:text-neutral-200" title={container.image || undefined}>{container.name}</div>}
            <div className="flex items-center gap-1.5 text-xs text-neutral-600 dark:text-neutral-300">
              <span className={`h-1.5 w-1.5 rounded-full ${cState?.dot || 'bg-neutral-400'}`} aria-hidden />
              {cState?.label || container.state}
              {agentd && container.state === 'running' && (
                <span className={agentd === 'connected' ? 'text-neutral-400 dark:text-neutral-500' : 'text-amber-600 dark:text-amber-400'}>
                  · aida-agentd {agentd}
                </span>
              )}
            </div>
            {profile && <div className="text-[11px] text-neutral-500 dark:text-neutral-400">{profile}</div>}
            {(container.outdated || container.update_available) && (
              <RecreateContainer container={container} onRecreate={onRecreateContainer} disabled={disabled} />
            )}
          </div>
        ) : (
          <p className="text-xs text-neutral-500 dark:text-neutral-400">Created when the agent starts.</p>
        )}
      </Section>

      <Section title="Earlier sessions" icon={History}>
        {sessions.length === 0 ? (
          <p className="text-xs text-neutral-500 dark:text-neutral-400">None yet.</p>
        ) : (
          <ul className="space-y-1">
            {sessions.map((s) => (
              <li key={s.id} className={`rounded-md px-2 py-1.5 ${viewingId === s.id ? 'bg-neutral-100 dark:bg-neutral-800' : ''}`}>
                <button
                  type="button"
                  onClick={() => onView(s.id)}
                  className="block w-full truncate text-left text-xs font-medium text-neutral-800 hover:underline dark:text-neutral-100"
                  title={s.title || 'Untitled session'}
                >
                  {s.title || 'Untitled session'}
                </button>
                <div className="mt-0.5 flex items-center gap-1 text-[11px] text-neutral-500 dark:text-neutral-400">
                  <span className="truncate">{sessionWhen(s.startedAt)} · {s.turns} turn{s.turns === 1 ? '' : 's'}</span>
                  <button
                    type="button"
                    onClick={() => onResume(s.id)}
                    disabled={!canResume}
                    title={canResume ? 'Resume this session with a new message' : 'Stop the running session first'}
                    className="ml-auto inline-flex flex-shrink-0 items-center gap-0.5 text-primary-700 hover:underline disabled:cursor-not-allowed disabled:text-neutral-400 disabled:no-underline dark:text-primary-400 dark:disabled:text-neutral-600"
                  >
                    <RotateCcw className="w-3 h-3" aria-hidden />
                    Resume
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Section>
    </div>
  );
};

export default AgentRail;
