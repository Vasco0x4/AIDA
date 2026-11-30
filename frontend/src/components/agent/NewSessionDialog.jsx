import { useEffect, useRef, useState } from 'react';
import { X } from '../icons';

/**
 * A new agent session on the assessment, next to the ones already there.
 *   - its goal: the first message;
 *   - its kind: Pentest (a lead that launches workers, one per mission) or
 *     Free (a plain conversation, no workers);
 *   - where it starts: the assessment's data with a fresh context, or a copy
 *     of another session's conversation;
 *   - its approvals: the command settings, or everything asked.
 * It runs in the assessment's container, with the same workspace.
 */
const KINDS = [
  { id: 'pentest', title: 'Pentest', detail: 'A lead that splits the work and launches workers, one per mission' },
  { id: 'free', title: 'Free', detail: 'A plain conversation with the whole assessment at hand, no workers' },
];

const Choice = ({ name, value, checked, onChange, title, detail, id }) => (
  <label htmlFor={id} className={`flex cursor-pointer items-start gap-2 rounded-lg border px-3 py-2 text-xs ${checked
    ? 'border-primary-400 bg-primary-50 dark:border-primary-700 dark:bg-primary-950/40'
    : 'border-neutral-200 hover:bg-neutral-50 dark:border-neutral-700 dark:hover:bg-neutral-800'}`}>
    <input id={id} type="radio" name={name} value={value} checked={checked} onChange={() => onChange(value)} className="mt-0.5 border-neutral-300 text-primary-600 focus:ring-primary-500 dark:border-neutral-600 dark:bg-neutral-800" />
    <span className="min-w-0">
      <span className="block font-medium text-neutral-900 dark:text-neutral-100">{title}</span>
      <span className="block text-neutral-500 dark:text-neutral-400">{detail}</span>
    </span>
  </label>
);

const NewSessionDialog = ({
  open, onClose, onCreate, sessions = [], forkFrom = null, activeCount = 0, maxSessions = null, containerName = null,
}) => {
  const [goal, setGoal] = useState('');
  const [kind, setKind] = useState('pentest');
  const [from, setFrom] = useState('fresh');
  const [source, setSource] = useState('');
  const [approval, setApproval] = useState('settings');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const goalRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    setError(null);
    setBusy(false);
    setGoal('');
    setFrom(forkFrom ? 'copy' : 'fresh');
    setSource(forkFrom || sessions[0]?.id || '');
    const copied = forkFrom && sessions.find((s) => s.id === forkFrom);
    setKind(copied?.kind || 'pentest');
    const t = setTimeout(() => goalRef.current?.focus(), 30);
    const onKey = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => {
      clearTimeout(t);
      document.removeEventListener('keydown', onKey);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, forkFrom]);

  if (!open) return null;
  const full = maxSessions !== null && activeCount >= maxSessions;

  const submit = async (e) => {
    e.preventDefault();
    if (!goal.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await onCreate({
        prompt: goal.trim(),
        kind,
        forkFrom: from === 'copy' && source ? source : null,
        approvalMode: approval,
      });
      onClose();
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/40 p-4 pt-[10vh]" role="presentation" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div role="dialog" aria-modal="true" aria-labelledby="new-session-title" className="w-full max-w-xl rounded-xl border border-neutral-200 bg-white shadow-2xl dark:border-neutral-700 dark:bg-neutral-900">
        <div className="flex items-start gap-2 border-b border-neutral-200 px-5 py-4 dark:border-neutral-700">
          <div className="min-w-0 flex-1">
            <h2 id="new-session-title" className="text-base font-semibold text-neutral-900 dark:text-neutral-100">New session</h2>
            <p className="mt-0.5 text-xs text-neutral-500 dark:text-neutral-400">
              It runs next to the other sessions, in the same container{containerName ? <> (<span className="font-mono">{containerName}</span>)</> : ''}, with the same workspace.
            </p>
          </div>
          <button type="button" onClick={onClose} className="rounded-md p-1.5 text-neutral-500 hover:bg-neutral-100 dark:text-neutral-400 dark:hover:bg-neutral-800" aria-label="Close">
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>
        <form onSubmit={submit} className="space-y-4 px-5 py-4">
          <div>
            <label htmlFor="new-session-goal" className="mb-1 block text-[11px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Goal</label>
            <textarea
              id="new-session-goal"
              ref={goalRef}
              rows={3}
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="What this session should do, e.g. “Dig into the whole authentication flow of app.example.test”"
              className="w-full resize-y rounded-lg border border-neutral-300 bg-white px-3 py-2 text-sm text-neutral-900 placeholder-neutral-400 focus:border-primary-500 focus:outline-none focus:ring-1 focus:ring-primary-500 dark:border-neutral-600 dark:bg-neutral-800 dark:text-neutral-100"
            />
            <p className="mt-1 text-[11px] text-neutral-500 dark:text-neutral-400">Its first line names the session; rename it any time.</p>
          </div>

          <fieldset>
            <legend className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Kind</legend>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {KINDS.map((k) => (
                <Choice key={k.id} id={`new-session-kind-${k.id}`} name="new-session-kind" value={k.id} checked={kind === k.id} onChange={setKind} title={k.title} detail={k.detail} />
              ))}
            </div>
          </fieldset>

          <fieldset>
            <legend className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Starts from</legend>
            <div className="space-y-2">
              <Choice id="new-session-from-fresh" name="new-session-from" value="fresh" checked={from === 'fresh'} onChange={setFrom}
                title="The assessment, with a fresh context" detail="Findings, recon, commands and workspace files, read through AIDA" />
              <div>
                <Choice id="new-session-from-copy" name="new-session-from" value="copy" checked={from === 'copy'} onChange={setFrom}
                  title="A copy of another session’s conversation" detail="It picks up that thread; the original goes on as it is" />
                {from === 'copy' && (
                  <div className="mt-2 pl-6">
                    <label htmlFor="new-session-source" className="sr-only">Session to copy</label>
                    <select
                      id="new-session-source"
                      value={source}
                      onChange={(e) => setSource(e.target.value)}
                      className="w-full rounded-md border border-neutral-300 bg-white px-2 py-1.5 text-xs text-neutral-900 dark:border-neutral-600 dark:bg-neutral-800 dark:text-neutral-100"
                    >
                      {sessions.length === 0 && <option value="">No session to copy yet</option>}
                      {sessions.map((s) => (
                        <option key={s.id} value={s.id}>{s.title || `Session ${s.id.slice(0, 8)}`}</option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            </div>
          </fieldset>

          <div>
            <label htmlFor="new-session-approvals" className="mb-1 block text-[11px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">Approvals</label>
            <select
              id="new-session-approvals"
              value={approval}
              onChange={(e) => setApproval(e.target.value)}
              className="w-full rounded-md border border-neutral-300 bg-white px-2 py-1.5 text-xs text-neutral-900 dark:border-neutral-600 dark:bg-neutral-800 dark:text-neutral-100 sm:w-72"
            >
              <option value="settings">Command settings (as on the Commands page)</option>
              <option value="ask_all">Ask for everything</option>
            </select>
          </div>

          {full && (
            <p className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
              {activeCount} sessions already run on this assessment (limit {maxSessions}). Pause or stop one, or raise the limit in Settings › AI.
            </p>
          )}
          {error && (
            <p role="alert" className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 dark:border-red-900/60 dark:bg-red-950/30 dark:text-red-300">{error}</p>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button type="button" onClick={onClose} className="rounded-md border border-neutral-300 px-3 py-1.5 text-xs font-medium text-neutral-700 hover:bg-neutral-50 dark:border-neutral-600 dark:text-neutral-200 dark:hover:bg-neutral-800">Cancel</button>
            <button
              type="submit"
              disabled={busy || !goal.trim() || (from === 'copy' && !source)}
              className="rounded-md bg-primary-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-primary-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busy ? 'Starting…' : 'Start session'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default NewSessionDialog;
