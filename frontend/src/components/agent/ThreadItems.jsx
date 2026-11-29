import { useState } from 'react';
import { Link } from 'react-router-dom';
import {
  AlertTriangle,
  Ban,
  Bot,
  Brain,
  Check,
  ChevronRight,
  CircleAlert,
  FilePen,
  FileText,
  GitFork,
  Globe,
  Hourglass,
  ListChecks,
  Loader2,
  Search,
  Shield,
  Square,
  Terminal,
  Wrench,
} from '../icons';
import SafeMarkdown from './SafeMarkdown';
import { CommandText } from './ApprovalCard';
import {
  formatDuration,
  isCommandTool,
  isSubagentTool,
  parseServerDate,
  toolInputText,
  toolIntent,
  toolKind,
  toolLabel,
  toolSummary,
  truncateOutput,
} from '../../utils/agentEvents';
import { getSeverityBadgeClass, getSeverityStripClass } from '../../utils/severity';

const KIND_ICON = {
  bash: Terminal,
  read: FileText,
  edit: FilePen,
  search: Search,
  web: Globe,
  task: GitFork,
  todo: ListChecks,
  mcp: Wrench,
  other: Wrench,
};

const clock = (at) => {
  const d = parseServerDate(at);
  return d ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
};
const fullTime = (at) => {
  const d = parseServerDate(at);
  return d ? d.toLocaleString() : undefined;
};

const PRE = 'm-0 overflow-auto rounded-md border px-3 py-2 font-mono text-xs leading-relaxed whitespace-pre-wrap break-words';
const PRE_TONE = 'border-neutral-200 bg-neutral-50 text-neutral-800 dark:border-neutral-700/80 dark:bg-neutral-950 dark:text-neutral-200';
const PRE_ERROR = 'border-red-200 bg-red-50 text-red-800 dark:border-red-900/60 dark:bg-red-950/40 dark:text-red-300';
const SECTION_LABEL = 'text-[10px] font-semibold uppercase tracking-wide text-neutral-400 dark:text-neutral-500';

/** The operator's message, right-aligned. */
export const UserBubble = ({ item, note }) => (
  <div className="flex justify-end pl-10">
    <div className="max-w-[85%]">
      <div className="rounded-2xl rounded-br-md bg-primary-50 px-3.5 py-2 text-sm leading-relaxed text-neutral-900 whitespace-pre-wrap break-words border border-primary-100 dark:bg-primary-950 dark:border-primary-900 dark:text-neutral-100">
        {item.text}
      </div>
      <div className="mt-0.5 pr-1 text-right text-[11px] text-neutral-400 dark:text-neutral-500" title={fullTime(item.at)}>
        {note || clock(item.at)}
      </div>
    </div>
  </div>
);

/** What a sub-agent was asked: folded, it isn't the operator speaking. */
export const SubagentPrompt = ({ item }) => (
  <details className="group text-xs text-neutral-500 dark:text-neutral-400">
    <summary className="flex cursor-pointer list-none items-center gap-1.5 py-0.5 [&::-webkit-details-marker]:hidden">
      <ChevronRight className="w-3 h-3 flex-shrink-0 transition-transform group-open:rotate-90" aria-hidden />
      <span className="font-medium">Task given</span>
      <span className="min-w-0 flex-1 truncate">{item.text.split('\n')[0]}</span>
    </summary>
    <div className="mt-1 ml-[18px] whitespace-pre-wrap leading-relaxed">{item.text}</div>
  </details>
);

/** The agent's text, as safe Markdown. */
export const AgentText = ({ item }) => (
  <div className="flex gap-2.5">
    <Bot className="mt-0.5 w-4 h-4 flex-shrink-0 text-neutral-400 dark:text-neutral-500" aria-hidden />
    <SafeMarkdown className="min-w-0 flex-1">{item.text}</SafeMarkdown>
  </div>
);

/** "Thought for N s", folded: what the agent believed, not what it proved. */
export const ThinkingRow = ({ item }) => {
  const body = item.text.trim();
  const label = item.seconds ? `Thought for ${item.seconds} s` : 'Thought';
  if (!body) {
    return (
      <div className="flex items-center gap-1.5 py-0.5 text-xs text-neutral-500 dark:text-neutral-400">
        <Brain className="w-3.5 h-3.5" aria-hidden />
        {label}
      </div>
    );
  }
  return (
    <details className="group text-xs text-neutral-500 dark:text-neutral-400">
      <summary className="flex w-fit cursor-pointer list-none items-center gap-1.5 rounded py-0.5 pr-1.5 hover:text-neutral-700 dark:hover:text-neutral-200 [&::-webkit-details-marker]:hidden">
        <ChevronRight className="w-3 h-3 flex-shrink-0 transition-transform group-open:rotate-90" aria-hidden />
        <Brain className="w-3.5 h-3.5" aria-hidden />
        {label}
      </summary>
      <div className="mt-1 ml-[18px] border-l-2 border-neutral-200 pl-3 italic leading-relaxed whitespace-pre-wrap dark:border-neutral-700">{body}</div>
    </details>
  );
};

/** How a decision on this call's approval went, under its output. */
const ApprovalOutcome = ({ request }) => {
  if (!request || request.status === 'pending') return null;
  const by = request.resolved_by ? ` by ${request.resolved_by}` : '';
  const when = request.resolved_at ? ` · ${clock(request.resolved_at)}` : '';
  if (request.status === 'approved' || request.status === 'executed') {
    return <p className="flex items-center gap-1.5 text-xs text-emerald-700 dark:text-emerald-400"><Shield className="w-3.5 h-3.5" aria-hidden />Approved{by}{when}</p>;
  }
  if (request.status === 'rejected') {
    return (
      <p className="flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-400">
        <Ban className="w-3.5 h-3.5" aria-hidden />
        Denied{by}{when}{request.rejection_reason ? `: ${request.rejection_reason}` : ''}
      </p>
    );
  }
  if (request.status === 'timeout') {
    return <p className="flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-400"><Hourglass className="w-3.5 h-3.5" aria-hidden />Approval timed out: the agent was refused{when}</p>;
  }
  return <p className="text-xs text-neutral-500">Approval: {request.status}</p>;
};

const StatusIcon = ({ status, request }) => {
  if (request?.status === 'pending' && status === 'running') {
    return <Hourglass className="w-3.5 h-3.5 flex-shrink-0 text-amber-500" aria-label="Waiting for approval" />;
  }
  if (status === 'running') return <Loader2 className="w-3.5 h-3.5 flex-shrink-0 animate-spin text-neutral-400" aria-label="Running" />;
  if (status === 'ok') return <Check className="w-3.5 h-3.5 flex-shrink-0 text-emerald-500" aria-label="Done" />;
  if (status === 'error') {
    if (request && (request.status === 'rejected' || request.status === 'timeout')) {
      return <Ban className="w-3.5 h-3.5 flex-shrink-0 text-amber-500" aria-label="Denied" />;
    }
    return <CircleAlert className="w-3.5 h-3.5 flex-shrink-0 text-red-500" aria-label="Failed" />;
  }
  return <Square className="w-3 h-3 flex-shrink-0 text-neutral-400" aria-label="Stopped" />;
};

/**
 * One tool call on one folded line: chevron, icon, the command in mono, the
 * time it took, its state. Open, it shows the input and the output (first
 * lines; the full output of a command is in Command History).
 * A sub-agent call (Task) shows its own thread under it, indented: a worker,
 * with its state and figures (`worker`). It opens by itself while one of its
 * commands waits for an approval (`hasPending`), so the card is never hidden.
 */
const WORKER_CHIP = {
  running: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300',
  completed: 'bg-neutral-100 text-neutral-600 dark:bg-neutral-800 dark:text-neutral-300',
  failed: 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300',
  stopped: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
};
const WORKER_WORD = { running: 'Running', completed: 'Done', failed: 'Failed', stopped: 'Stopped' };

const WorkerChip = ({ worker, hasPending }) => {
  if (!worker) return null;
  const word = hasPending ? 'Waiting for you' : WORKER_WORD[worker.status] || 'Running';
  const tone = hasPending ? 'bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-300' : WORKER_CHIP[worker.status] || WORKER_CHIP.running;
  const bits = [worker.toolUses ? `${worker.toolUses} tools` : null, worker.commands ? `${worker.commands} cmds` : null].filter(Boolean);
  return (
    <span className="flex flex-shrink-0 items-center gap-1.5">
      {bits.length > 0 && <span className="hidden text-[11px] tabular-nums text-neutral-400 sm:inline dark:text-neutral-500">{bits.join(' · ')}</span>}
      <span className={`rounded px-1.5 py-px text-[10px] font-medium ${tone}`}>{word}</span>
    </span>
  );
};

export const ToolRow = ({ item, assessmentId, request, approvalSlot, worker = null, hasPending = false, children }) => {
  const subagent = isSubagentTool(item.name);
  const [open, setOpen] = useState(false);
  const [showChildren, setShowChildren] = useState(true);
  const kind = toolKind(item.name);
  const Icon = KIND_ICON[kind] || Wrench;
  const intent = toolIntent(item.name, item.input);
  const summary = toolSummary(item.name, item.input);
  const command = isCommandTool(item.name);
  const label = subagent ? 'Worker' : command && item.name === 'Bash' ? null : toolLabel(item.name);
  const output = item.result ? truncateOutput(item.result.text) : null;
  const duration = item.durationMs !== null ? formatDuration(item.durationMs) : '';
  const childrenShown = subagent && (showChildren || hasPending);
  const expanded = subagent ? childrenShown : open;

  return (
    <div className="min-w-0 scroll-mt-4 rounded-md" id={subagent && item.toolUseId ? `worker-${item.toolUseId}` : undefined}>
      <button
        type="button"
        onClick={() => (subagent ? setShowChildren((v) => !v) : setOpen((v) => !v))}
        aria-expanded={expanded}
        title={intent || undefined}
        className="group flex w-full min-w-0 items-center gap-2 rounded-md px-1.5 py-1 text-left hover:bg-neutral-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 dark:hover:bg-neutral-800/70"
      >
        <ChevronRight className={`w-3 h-3 flex-shrink-0 text-neutral-400 transition-transform ${expanded ? 'rotate-90' : ''}`} aria-hidden />
        <Icon className="w-3.5 h-3.5 flex-shrink-0 text-neutral-500 dark:text-neutral-400" aria-hidden />
        {label && <span className="flex-shrink-0 text-xs font-medium text-neutral-600 dark:text-neutral-300">{label}</span>}
        <span className={`min-w-0 flex-1 truncate text-[0.8125rem] text-neutral-800 dark:text-neutral-200 ${subagent ? '' : 'font-mono'}`}>
          {summary || <span className="text-neutral-400">{toolLabel(item.name)}</span>}
        </span>
        {subagent && <WorkerChip worker={worker} hasPending={hasPending} />}
        <span className="flex-shrink-0 text-[11px] tabular-nums text-neutral-400 dark:text-neutral-500">{duration}</span>
        <StatusIcon status={item.status} request={request} />
      </button>

      {!subagent && open && (
        <div className="ml-[26px] mt-1 mb-2 space-y-2">
          {intent && <p className="text-xs text-neutral-500 dark:text-neutral-400">{intent}</p>}
          {command ? (
            <pre className={`${PRE} ${PRE_TONE} max-h-48`}>
              <span className="select-none text-neutral-400">$ </span>
              <CommandText command={toolInputText(item.input)} />
            </pre>
          ) : (
            <div className="space-y-1">
              <div className={SECTION_LABEL}>Input</div>
              <pre className={`${PRE} ${PRE_TONE} max-h-48`}>{toolInputText(item.input)}</pre>
            </div>
          )}
          {output && (
            <div className="space-y-1">
              <div className={SECTION_LABEL}>{item.result.isError ? 'Output · error' : 'Output'}</div>
              <pre className={`${PRE} ${item.result.isError ? PRE_ERROR : PRE_TONE} max-h-80`}>
                {output.text || <span className="italic text-neutral-400">(no output)</span>}
                {output.truncated && (
                  <span className="block pt-1 text-neutral-400">… {output.hiddenLines > 0 ? `${output.hiddenLines} more line${output.hiddenLines === 1 ? '' : 's'}` : 'more'}</span>
                )}
              </pre>
            </div>
          )}
          {!item.result && item.status === 'running' && !request && <p className="text-xs text-neutral-400">Running…</p>}
          {(item.status === 'stopped' || item.status === 'interrupted') && !item.result && <p className="text-xs text-neutral-400">No result: the turn ended first.</p>}
          <ApprovalOutcome request={request} />
          {command && assessmentId && item.result && !['rejected', 'timeout'].includes(request?.status) && (
            <Link to={`/assessments/${assessmentId}#command-history`} className="inline-block text-xs text-primary-700 hover:underline dark:text-primary-400">
              Full output in Command History →
            </Link>
          )}
        </div>
      )}

      {approvalSlot && <div className="ml-[26px] mt-1.5 mb-2">{approvalSlot}</div>}

      {childrenShown && (
        <div className="ml-[13px] mt-1 border-l-2 border-neutral-200 pl-3.5 space-y-2 dark:border-neutral-700">
          {children}
          {item.result && (
            <details className="group">
              <summary className="flex w-fit cursor-pointer list-none items-center gap-1.5 py-0.5 text-xs text-neutral-500 hover:text-neutral-700 dark:text-neutral-400 dark:hover:text-neutral-200 [&::-webkit-details-marker]:hidden">
                <ChevronRight className="w-3 h-3 transition-transform group-open:rotate-90" aria-hidden />
                {item.result.isError ? 'Worker failed' : 'Worker report'}
              </summary>
              <pre className={`${PRE} ${item.result.isError ? PRE_ERROR : PRE_TONE} mt-1 max-h-80`}>{truncateOutput(item.result.text, { maxLines: 80 }).text}</pre>
            </details>
          )}
          {!item.result && item.status === 'running' && (
            <p className="flex items-center gap-1.5 text-xs text-neutral-400"><Loader2 className="w-3 h-3 animate-spin" aria-hidden />Working on its mission…</p>
          )}
        </div>
      )}
    </div>
  );
};

const CARD_LABEL = { finding: 'Finding added', observation: 'Observation added', info: 'Info added' };

/** A card the agent recorded with add_card: title, severity and target; opens the card on the assessment page. */
export const FindingCard = ({ item, assessmentId }) => {
  const severity = item.severity || (item.cardType === 'finding' ? null : 'INFO');
  const label = CARD_LABEL[item.cardType] || 'Card added';
  const failed = item.status === 'error' || (item.result && item.cardId === null);
  const body = (
    <div className={`flex items-start gap-3 rounded-lg border border-l-4 bg-white px-3.5 py-2.5 dark:bg-neutral-900 ${failed ? 'border-red-200 border-l-red-400 dark:border-red-900/60' : `border-neutral-200 dark:border-neutral-700 ${getSeverityStripClass(severity)}`}`}>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2 text-[11px] font-medium uppercase tracking-wide text-neutral-500 dark:text-neutral-400">
          {failed ? <AlertTriangle className="w-3.5 h-3.5 text-red-500" aria-hidden /> : <Shield className="w-3.5 h-3.5" aria-hidden />}
          {failed ? 'Card not added' : item.status === 'running' ? 'Adding a card…' : label}
        </div>
        <div className="mt-0.5 truncate text-sm font-medium text-neutral-900 dark:text-neutral-100">{item.title}</div>
        {item.target && <div className="mt-0.5 truncate font-mono text-xs text-neutral-500 dark:text-neutral-400">{item.target}</div>}
        {failed && item.result?.text && <div className="mt-1 text-xs text-red-600 dark:text-red-400">{item.result.text.slice(0, 300)}</div>}
      </div>
      {severity && item.cardType === 'finding' && (
        <span className={`flex-shrink-0 rounded border px-1.5 py-0.5 text-[11px] font-semibold ${getSeverityBadgeClass(severity)}`}>{severity}</span>
      )}
      {item.cardType !== 'finding' && (
        <span className="flex-shrink-0 rounded border border-neutral-200 px-1.5 py-0.5 text-[11px] font-medium capitalize text-neutral-600 dark:border-neutral-700 dark:text-neutral-300">{item.cardType}</span>
      )}
      {item.status === 'running' && <Loader2 className="w-4 h-4 flex-shrink-0 animate-spin text-neutral-400" aria-hidden />}
    </div>
  );
  if (item.cardId && assessmentId) {
    return (
      <Link
        to={`/assessments/${assessmentId}#card-${item.cardId}`}
        className="block rounded-lg transition hover:shadow-md focus:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        title="Open this card on the assessment page"
      >
        {body}
      </Link>
    );
  }
  return body;
};

/** Where a session (or a resumed one) starts. */
export const SessionRow = ({ item }) => {
  const mcpDown = item.mcp.filter((s) => s.status && s.status !== 'connected');
  return (
    <div className="flex items-center gap-3 py-1 text-[11px] text-neutral-400 dark:text-neutral-500" title={fullTime(item.at)}>
      <span className="h-px flex-1 bg-neutral-200 dark:bg-neutral-700" />
      <span className="whitespace-nowrap">
        Session started · {clock(item.at)}
        {item.model && <> · <span className="font-mono">{item.model}</span></>}
        {item.mcp.length > 0 && (mcpDown.length
          ? <span className="text-amber-600 dark:text-amber-400"> · AIDA MCP {mcpDown[0].status}</span>
          : ' · AIDA MCP connected')}
      </span>
      <span className="h-px flex-1 bg-neutral-200 dark:bg-neutral-700" />
    </div>
  );
};

const RESULT_TEXT = {
  success: 'Turn finished',
  error_max_turns: 'Stopped: maximum number of turns reached',
  error_during_execution: 'Stopped by an error',
  interrupted: 'Interrupted',
};

/** The end of a turn (the SDK's result): turns, time, cost. */
export const ResultRow = ({ item }) => {
  const bits = [];
  if (item.numTurns !== null) bits.push(`${item.numTurns} turn${item.numTurns === 1 ? '' : 's'}`);
  if (item.durationMs !== null) bits.push(formatDuration(item.durationMs));
  if (item.costUsd !== null) bits.push(`$${item.costUsd.toFixed(2)}`);
  const text = RESULT_TEXT[item.subtype] || (item.isError ? 'Turn failed' : 'Turn finished');
  return (
    <div className={`flex items-center gap-2 py-1 text-xs ${item.isError ? 'text-red-600 dark:text-red-400' : 'text-neutral-500 dark:text-neutral-400'}`} title={fullTime(item.at)}>
      {item.isError ? <CircleAlert className="w-3.5 h-3.5" aria-hidden /> : <Check className="w-3.5 h-3.5 text-emerald-500" aria-hidden />}
      <span className="font-medium">{text}</span>
      {bits.length > 0 && <span>· {bits.join(' · ')}</span>}
    </div>
  );
};

const STATE_TEXT = {
  interrupted: { text: 'Interrupted. Send a message to go on.', tone: 'muted' },
  ended: { text: 'Session stopped. Send a message to resume it.', tone: 'muted' },
  held_by_terminal: { text: 'Handed over to the terminal (aida run). The console only watches until you take it back.', tone: 'violet' },
  budget_reached: { text: 'Budget reached: the LLM gateway refuses further calls for this assessment.', tone: 'red' },
  error: { text: 'The agent stopped on an error.', tone: 'red' },
};
const STATE_TONE = {
  muted: 'text-neutral-500 dark:text-neutral-400',
  violet: 'text-violet-700 bg-violet-50 border border-violet-200 dark:text-violet-300 dark:bg-violet-950/30 dark:border-violet-900/60 rounded-md px-3 py-2',
  red: 'text-red-700 bg-red-50 border border-red-200 dark:text-red-300 dark:bg-red-950/30 dark:border-red-900/60 rounded-md px-3 py-2',
};

/** A state change worth a line (interrupted, stopped, budget reached…). */
export const StateRow = ({ item }) => {
  const info = STATE_TEXT[item.state] || { text: item.state, tone: 'muted' };
  return (
    <div className={`flex items-start gap-2 py-1 text-xs ${STATE_TONE[info.tone]}`} title={fullTime(item.at)}>
      {info.tone === 'red' ? <AlertTriangle className="mt-px w-3.5 h-3.5 flex-shrink-0" aria-hidden /> : <Square className="mt-0.5 w-3 h-3 flex-shrink-0" aria-hidden />}
      <span>
        {info.text}
        {item.detail && <span className="opacity-80"> ({item.detail})</span>}
        {item.state === 'budget_reached' && (
          <> <Link to="/settings?tab=ai" className="underline underline-offset-2">Settings › AI</Link></>
        )}
      </span>
    </div>
  );
};

/** An error aida-agentd reported. */
export const ErrorRow = ({ item }) => (
  <div className="flex items-start gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 dark:border-red-900/60 dark:bg-red-950/30 dark:text-red-300" title={fullTime(item.at)}>
    <CircleAlert className="mt-px w-3.5 h-3.5 flex-shrink-0" aria-hidden />
    <span>
      {item.code && <span className="font-mono font-semibold">{item.code}</span>}
      {item.code && item.message && ': '}
      {item.message}
    </span>
  </div>
);

/** Other system notes (context compacted…). */
export const SystemRow = ({ item }) => (
  <div className="py-0.5 text-center text-[11px] text-neutral-400 dark:text-neutral-500" title={fullTime(item.at)}>{item.text}</div>
);
