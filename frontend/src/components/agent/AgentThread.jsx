import { useEffect, useMemo, useRef, useState } from 'react';
import ApprovalCard from './ApprovalCard';
import {
  AgentText,
  ErrorRow,
  FindingCard,
  ResultRow,
  SessionRow,
  StateRow,
  SubagentPrompt,
  SystemRow,
  ThinkingRow,
  ToolRow,
  UserBubble,
} from './ThreadItems';
import { approvalReason } from '../../utils/agentApproval';
import { isSubagentTool } from '../../utils/agentEvents';

const PAGE = 250;

/** toolUseId of every call inside a worker -> that worker's launch item. */
function workerOwners(items) {
  const owners = new Map();
  const walk = (list, owner) => {
    for (const it of list) {
      if (it.toolUseId && owner) owners.set(it.toolUseId, owner);
      if (it.children?.length) walk(it.children, it.kind === 'tool' && isSubagentTool(it.name) ? it : owner);
    }
  };
  walk(items, null);
  return owners;
}

const scrollToApproval = (id) => {
  document.getElementById(`approval-${id}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
};

function countDeep(items) {
  let n = 0;
  for (const it of items) {
    n += 1;
    if (it.children?.length) n += countDeep(it.children);
    if (it.result) n += 1;
  }
  return n;
}

/**
 * Keep the thread pinned to the bottom as it grows, but only while the
 * reader is there: scrolling up to read must never be undone by a new line
 * (the SaaS kit's useStickToBottom). Sizes are watched too, so a late layout
 * change (the message box growing, a block rendering) doesn't unpin it.
 */
function useStickToBottom(ref, contentRef, dep) {
  const pinned = useRef(true);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const onScroll = () => {
      pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    };
    const stick = () => {
      if (pinned.current) el.scrollTop = el.scrollHeight;
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    let observer = null;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(stick);
      observer.observe(el);
      if (contentRef.current) observer.observe(contentRef.current);
    }
    return () => {
      el.removeEventListener('scroll', onScroll);
      observer?.disconnect();
    };
  }, [ref, contentRef]);
  useEffect(() => {
    const el = ref.current;
    if (el && pinned.current) el.scrollTop = el.scrollHeight;
  }, [ref, dep]);
}

const originOf = (request) => {
  if (request.phase === 'agent') return 'Asked by the agent';
  if (request.phase) return `execute() · ${request.phase}`;
  return null;
};

/**
 * The scrolling thread of the console: the session's items (sub-agents nested
 * under their call), approval cards under the call that waits, then the
 * messages just sent and the approvals no call of this thread claims.
 */
const AgentThread = ({
  items,
  assessmentId,
  approvals,
  approvalContext,
  onDecide,
  onApprovalExpire,
  optimistic = [],
  banner = null,
  empty = null,
  working = false,
  workersByTool = null,
}) => {
  const ref = useRef(null);
  const contentRef = useRef(null);
  const [limit, setLimit] = useState(PAGE);
  const pendingCount = approvals.unmatched.filter((r) => r.status === 'pending').length;
  const owners = useMemo(() => workerOwners(items), [items]);
  const pendingIds = useMemo(() => {
    const ids = new Set();
    for (const [toolUseId, r] of approvals.byTool) if (r.status === 'pending') ids.add(toolUseId);
    return ids;
  }, [approvals]);
  const pendingInside = (item) => (item.children || []).some(
    (c) => (c.toolUseId && pendingIds.has(c.toolUseId)) || pendingInside(c),
  );
  // Workers' commands that wait: listed on top, a worker's thread may be far up.
  const waitingInWorkers = [...pendingIds]
    .filter((id) => owners.has(id))
    .map((id) => ({ request: approvals.byTool.get(id), owner: owners.get(id) }));
  const tail = useMemo(() => countDeep(items), [items]) + optimistic.length * 1000 + pendingCount * 100000;
  useStickToBottom(ref, contentRef, tail);

  const reasonFor = (request) => approvalReason({
    matchedKeywords: request.matched_keywords,
    approvalMode: approvalContext.approvalMode,
    executionMode: approvalContext.executionMode,
  });

  const card = (request, origin = null) => (
    <div key={`approval-${request.id}`} id={`approval-${request.id}`} className="scroll-mt-24">
      <ApprovalCard
        request={request}
        reason={reasonFor(request)}
        timeoutSeconds={approvalContext.timeoutSeconds}
        onDecide={onDecide}
        onExpire={onApprovalExpire}
        origin={origin}
      />
    </div>
  );

  const workerName = (launch) => workersByTool?.get(launch.toolUseId)?.mission || launch.input?.description || 'Worker';

  const renderItem = (item, depth) => {
    switch (item.kind) {
      case 'user':
        return depth > 0 || item.parentToolUseId ? <SubagentPrompt key={item.key} item={item} /> : <UserBubble key={item.key} item={item} />;
      case 'text':
        return <AgentText key={item.key} item={item} />;
      case 'thinking':
        return <ThinkingRow key={item.key} item={item} />;
      case 'tool': {
        const request = item.toolUseId ? approvals.byTool.get(item.toolUseId) : null;
        const waiting = request?.status === 'pending' && item.status === 'running';
        const worker = isSubagentTool(item.name) && item.toolUseId ? workersByTool?.get(item.toolUseId) || null : null;
        return (
          <ToolRow
            key={item.key}
            item={item}
            assessmentId={assessmentId}
            request={request}
            approvalSlot={waiting ? card(request) : null}
            worker={worker}
            hasPending={isSubagentTool(item.name) && pendingInside(item)}
          >
            {item.children.length ? item.children.map((c) => renderItem(c, depth + 1)) : null}
          </ToolRow>
        );
      }
      case 'card':
        return <FindingCard key={item.key} item={item} assessmentId={assessmentId} />;
      case 'session':
        return <SessionRow key={item.key} item={item} />;
      case 'result':
        return <ResultRow key={item.key} item={item} />;
      case 'state':
        return <StateRow key={item.key} item={item} />;
      case 'error':
        return <ErrorRow key={item.key} item={item} />;
      case 'system':
        return <SystemRow key={item.key} item={item} />;
      default:
        return null;
    }
  };

  const hidden = Math.max(0, items.length - limit);
  const shown = hidden ? items.slice(-limit) : items;
  const unmatchedPending = approvals.unmatched.filter((r) => r.status === 'pending');
  // Requests no call of this thread claims still show, under the empty state.
  const nothing = items.length === 0 && optimistic.length === 0;

  return (
    <div ref={ref} className="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-6" aria-live="polite" aria-relevant="additions">
      <div ref={contentRef} className="mx-auto max-w-3xl space-y-3">
        {banner}
        {waitingInWorkers.length > 0 && (
          <div className="sticky top-0 z-10 rounded-lg border border-amber-300 bg-amber-50/95 px-3 py-2 text-xs text-amber-900 shadow-sm backdrop-blur dark:border-amber-800 dark:bg-amber-950/90 dark:text-amber-200" role="status">
            <div className="font-semibold">
              Waiting for you: {waitingInWorkers.length} command{waitingInWorkers.length === 1 ? '' : 's'} from workers
            </div>
            <ul className="mt-1 space-y-0.5">
              {waitingInWorkers.map(({ request, owner }) => (
                <li key={request.id} className="flex min-w-0 items-center gap-2">
                  <span className="min-w-0 truncate font-mono">{request.command}</span>
                  <span className="flex-shrink-0 text-amber-700 dark:text-amber-400">· {workerName(owner)}</span>
                  <button type="button" onClick={() => scrollToApproval(request.id)} className="ml-auto flex-shrink-0 font-medium underline-offset-2 hover:underline">
                    Show
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {nothing && empty}
        {hidden > 0 && (
          <div className="text-center">
            <button
              type="button"
              onClick={() => setLimit((l) => l + PAGE)}
              className="rounded-md border border-neutral-200 px-3 py-1 text-xs text-neutral-600 hover:bg-neutral-50 dark:border-neutral-700 dark:text-neutral-300 dark:hover:bg-neutral-800"
            >
              Show {Math.min(PAGE, hidden)} earlier item{Math.min(PAGE, hidden) === 1 ? '' : 's'} ({hidden} hidden)
            </button>
          </div>
        )}
        {shown.map((item) => renderItem(item, 0))}
        {optimistic.map((o) => (
          <UserBubble
            key={o.id}
            item={{ text: o.text, at: o.at }}
            note={o.status === 'sending'
              ? (o.mode === 'message' ? 'Sending…' : 'Starting the agent… (up to a minute)')
              : 'Sent · the agent reads it at its next step'}
          />
        ))}
        {unmatchedPending.map((r) => card(r, originOf(r)))}
        {working && (
          <div className="flex items-center gap-1.5 pl-1 text-[11px] text-neutral-400 dark:text-neutral-500">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" aria-hidden />
            Working…
          </div>
        )}
      </div>
    </div>
  );
};

export default AgentThread;
