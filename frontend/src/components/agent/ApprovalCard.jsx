import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, Check, Hourglass, ShieldAlert, X } from '../icons';
import {
  commandSegments,
  commandShape,
  formatCountdown,
  remainingSeconds,
  suspiciousCharacters,
  verdictFromError,
  verdictMessage,
} from '../../utils/agentApproval';
import { timeOf } from '../../utils/agentEvents';

/** The command exactly as bash reads it: invisible characters shown, look-alikes marked. */
export const CommandText = ({ command }) => {
  const segments = useMemo(() => commandSegments(command), [command]);
  return segments.map((s, i) => {
    if (s.type === 'text') return <span key={i}>{s.text}</span>;
    if (s.type === 'invisible') {
      return (
        <span
          key={i}
          className="mx-px rounded bg-red-100 px-1 align-middle font-sans text-[10px] font-semibold text-red-700 dark:bg-red-900/50 dark:text-red-300"
          title={`Invisible character ${s.code}`}
        >
          {s.code}
        </span>
      );
    }
    return (
      <span key={i} className="rounded-sm bg-amber-200 text-amber-900 underline decoration-wavy decoration-amber-600 dark:bg-amber-700/50 dark:text-amber-100" title={`${s.code} is not a plain ASCII character`}>
        {s.text}
      </span>
    );
  });
};

const Reason = ({ reason }) => {
  const settings = (
    <Link to="/commands?tab=approval" className="underline underline-offset-2 hover:text-amber-950 dark:hover:text-amber-100">
      command settings
    </Link>
  );
  if (reason.kind === 'keywords') {
    const [first, ...rest] = reason.keywords;
    return (
      <>
        Matches the filter keyword{rest.length ? 's' : ''}{' '}
        {[first, ...rest].map((k, i) => (
          <span key={k}>
            {i > 0 && (i === rest.length ? ' and ' : ', ')}
            <code className="rounded bg-amber-100 px-1 font-mono text-[0.8125rem] dark:bg-amber-900/50">{k}</code>
          </span>
        ))}{' '}
        in your {settings}
      </>
    );
  }
  if (reason.kind === 'ask_all') return <>You chose <strong className="font-semibold">Ask for everything</strong> for this agent.</>;
  if (reason.kind === 'closed') return <>Your {settings} are set to Closed: every command needs your approval.</>;
  return <>Your {settings} ask for approval for this command.</>;
};

/**
 * A command of the agent waiting for approval, in the thread (amber): the
 * command exactly, why it waits, the time left, Approve and Deny with reason.
 * Decides through the existing /api/pending-commands/{id}/approve|reject.
 */
const ApprovalCard = ({ request, reason, timeoutSeconds, onDecide, onExpire, origin = null }) => {
  const [now, setNow] = useState(() => Date.now());
  const [denying, setDenying] = useState(false);
  const [denyReason, setDenyReason] = useState('');
  const [busy, setBusy] = useState(null); // 'approve' | 'deny'
  const [verdict, setVerdict] = useState(null);
  const expired = useRef(false);
  const reasonInput = useRef(null);

  const total = Number(request.timeout_seconds ?? timeoutSeconds) || null;
  const left = remainingSeconds(request.created_at, total, now);
  const pct = left !== null && total ? Math.max(0, Math.min(100, (left / total) * 100)) : null;
  const command = String(request.command ?? '');
  const shape = commandShape(command);
  const odd = useMemo(() => suspiciousCharacters(command), [command]);

  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    if (left === 0 && !expired.current) {
      expired.current = true;
      onExpire?.();
    }
  }, [left, onExpire]);

  useEffect(() => {
    if (denying) reasonInput.current?.focus();
  }, [denying]);

  const decide = async (approve) => {
    setBusy(approve ? 'approve' : 'deny');
    setVerdict(null);
    const sent = approve ? null : denyReason.trim();
    try {
      const row = await onDecide(request.id, approve, sent);
      setVerdict(verdictMessage(approve, row, sent));
    } catch (e) {
      setVerdict(verdictFromError(e.response?.data?.detail || e.message));
    } finally {
      setBusy(null);
    }
  };

  const askedAt = timeOf(request.created_at);

  return (
    <section
      className="overflow-hidden rounded-lg border border-amber-300 bg-amber-50 text-amber-900 shadow-sm dark:border-amber-700/70 dark:bg-amber-950/40 dark:text-amber-200"
      aria-label="Command waiting for approval"
    >
      {pct !== null && (
        <div className="h-1 bg-amber-100 dark:bg-amber-900/40" aria-hidden>
          <div className="h-full bg-amber-500 transition-[width] duration-1000 ease-linear" style={{ width: `${pct}%` }} />
        </div>
      )}
      <div className="px-3.5 py-3 space-y-2.5">
        <header className="flex items-center gap-2">
          <ShieldAlert className="w-4 h-4 flex-shrink-0 text-amber-600 dark:text-amber-400" aria-hidden />
          <h3 className="text-sm font-semibold">Approval needed</h3>
          {origin && <span className="text-xs text-amber-700/80 dark:text-amber-300/80">{origin}</span>}
          <span className="ml-auto inline-flex items-center gap-1 text-xs font-medium tabular-nums" title={askedAt ? `Asked at ${new Date(askedAt).toLocaleTimeString()}` : undefined}>
            <Hourglass className="w-3.5 h-3.5" aria-hidden />
            {left === null ? 'Waiting' : left > 0 ? `${formatCountdown(left)} left` : 'Timing out…'}
          </span>
        </header>

        <pre className="max-h-60 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md border border-amber-200 bg-white px-3 py-2 font-mono text-[0.8125rem] leading-relaxed text-neutral-900 dark:border-amber-800/70 dark:bg-neutral-950 dark:text-neutral-100">
          <CommandText command={command} />
        </pre>

        <p className="text-xs leading-relaxed"><Reason reason={reason} /></p>
        {shape && <p className="text-xs text-amber-800 dark:text-amber-300">{shape}</p>}
        {odd.length > 0 && (
          <p className="flex items-start gap-1.5 rounded-md bg-red-50 px-2 py-1.5 text-xs text-red-700 dark:bg-red-950/50 dark:text-red-300">
            <AlertTriangle className="mt-0.5 w-3.5 h-3.5 flex-shrink-0" aria-hidden />
            <span>
              This command holds {odd.length === 1 ? 'a character' : 'characters'} that {odd.length === 1 ? 'is' : 'are'} invisible or not plain ASCII ({odd.map((c) => c.code).join(', ')}). {odd.length === 1 ? 'It is' : 'They are'} marked above: check before you approve.
            </span>
          </p>
        )}

        {denying ? (
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              decide(false);
            }}
          >
            <label htmlFor={`deny-${request.id}`} className="sr-only">Reason shown to the agent</label>
            <input
              id={`deny-${request.id}`}
              ref={reasonInput}
              value={denyReason}
              onChange={(e) => setDenyReason(e.target.value)}
              maxLength={2000}
              placeholder="Reason shown to the agent (optional)"
              className="min-w-0 flex-1 rounded-md border border-amber-300 bg-white px-2.5 py-1.5 text-sm text-neutral-900 placeholder:text-neutral-400 focus:outline-none focus:ring-2 focus:ring-amber-400 dark:border-amber-700 dark:bg-neutral-900 dark:text-neutral-100"
            />
            <button
              type="submit"
              disabled={busy !== null}
              className="inline-flex items-center gap-1.5 rounded-md border border-red-300 bg-white px-3 py-1.5 text-sm font-medium text-red-700 hover:bg-red-50 disabled:opacity-50 dark:border-red-800 dark:bg-neutral-900 dark:text-red-300 dark:hover:bg-red-950/40"
            >
              <X className="w-3.5 h-3.5" aria-hidden />
              {busy === 'deny' ? 'Denying…' : 'Deny'}
            </button>
            <button
              type="button"
              onClick={() => setDenying(false)}
              disabled={busy !== null}
              className="px-2 py-1.5 text-sm text-amber-800 hover:underline dark:text-amber-300"
            >
              Cancel
            </button>
          </form>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => decide(true)}
              disabled={busy !== null}
              className="inline-flex items-center gap-1.5 rounded-md bg-primary-600 px-3.5 py-1.5 text-sm font-semibold text-white shadow-sm hover:bg-primary-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 focus-visible:ring-offset-1 disabled:opacity-50"
            >
              <Check className="w-4 h-4" aria-hidden />
              {busy === 'approve' ? 'Approving…' : 'Approve'}
            </button>
            <button
              type="button"
              onClick={() => setDenying(true)}
              disabled={busy !== null}
              className="inline-flex items-center gap-1.5 rounded-md border border-amber-300 bg-white px-3 py-1.5 text-sm font-medium text-neutral-800 hover:bg-amber-100/60 disabled:opacity-50 dark:border-amber-700 dark:bg-neutral-900 dark:text-neutral-200 dark:hover:bg-neutral-800"
            >
              Deny with reason
            </button>
          </div>
        )}

        {verdict && (
          <p role="status" className={`text-xs ${verdict.ok ? 'text-emerald-700 dark:text-emerald-400' : 'text-red-700 dark:text-red-400'}`}>
            {verdict.text}
          </p>
        )}
      </div>
    </section>
  );
};

export default ApprovalCard;
