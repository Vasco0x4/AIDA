/**
 * One session's numbers at a glance, under the agent panel's header: how
 * full the lead's context is (the prompt of its latest call against the
 * model's window), the commands it ran and those waiting for you, the
 * findings since it started. The model and the cost sit on one small line:
 * the budget is there when needed, not in the way.
 */

const money = (v) => {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
};
const tokens = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n || 0));
const contextTone = (pct) => (pct >= 85 ? 'bg-red-500' : pct >= 70 ? 'bg-amber-500' : 'bg-primary-500');

const Stat = ({ label, value, sub, subTone = '', bar = null, onClick, title }) => {
  const body = (
    <>
      <span className="block text-[10px] font-semibold uppercase tracking-wide text-neutral-500 dark:text-neutral-400">{label}</span>
      <span className="block text-base font-semibold tabular-nums leading-tight text-neutral-900 dark:text-neutral-100">{value}</span>
      {bar !== null && (
        <span className="mt-1 block h-1 overflow-hidden rounded-full bg-neutral-200 dark:bg-neutral-700" aria-hidden>
          <span className={`block h-full rounded-full ${contextTone(bar)}`} style={{ width: `${Math.max(2, Math.min(100, bar))}%` }} />
        </span>
      )}
      <span className={`mt-0.5 block truncate text-[11px] ${subTone || 'text-neutral-500 dark:text-neutral-400'}`}>{sub}</span>
    </>
  );
  const cls = 'min-w-0 px-3 py-2 text-left';
  return onClick ? (
    <button type="button" onClick={onClick} title={title} className={`${cls} hover:bg-neutral-50 dark:hover:bg-neutral-800/70`}>{body}</button>
  ) : (
    <div className={cls} title={title}>{body}</div>
  );
};

const MetricsStrip = ({ session, budget, onShowCommands, onShowFindings }) => {
  const n = session?.numbers || {};
  const ctx = n.context;
  const waiting = Number(n.waiting_approval) || 0;
  return (
    <div className="border-b border-neutral-200 dark:border-neutral-700">
      <div className="grid grid-cols-3 divide-x divide-neutral-200 dark:divide-neutral-700">
        <Stat
          label="Context"
          value={ctx ? `${Math.round(ctx.percent)}%` : '—'}
          bar={ctx ? ctx.percent : null}
          sub={ctx ? `${tokens(ctx.tokens)} / ${tokens(ctx.window)} tokens` : 'after its first call'}
          title="How full the lead's model context is: the prompt of its latest call against the model's window. Claude Code compacts the conversation when it nears the top."
        />
        <Stat
          label="Commands"
          value={n.commands ?? 0}
          sub={waiting ? `${waiting} waiting for you` : 'none waiting'}
          subTone={waiting ? 'font-medium text-amber-700 dark:text-amber-400' : ''}
          onClick={onShowCommands}
          title="Commands this session ran, its workers included"
        />
        <Stat
          label="Findings"
          value={n.findings ?? 0}
          sub="since it started"
          onClick={onShowFindings}
          title="Findings recorded on the assessment since this session started"
        />
      </div>
      <div className="flex items-center gap-2 border-t border-neutral-100 px-3 py-1 text-[11px] text-neutral-500 dark:border-neutral-800 dark:text-neutral-400">
        <span className="min-w-0 truncate font-mono">{session?.model || 'Model chosen at start'}</span>
        <span className="ml-auto flex-shrink-0 tabular-nums" title="This session's cost · the assessment's spend and budget (Settings › AI)">
          {money(n.cost_usd)}
          {budget?.cap_usd != null && <span className="text-neutral-400 dark:text-neutral-500"> · {money(budget.spent_usd)} of {money(budget.cap_usd)}</span>}
        </span>
      </div>
    </div>
  );
};

export default MetricsStrip;
