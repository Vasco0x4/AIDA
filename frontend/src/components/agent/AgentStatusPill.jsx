import { Link } from 'react-router-dom';
import { agentStateInfo } from '../../utils/agentStatus';

// Static class strings: Tailwind must see them literally.
const TONES = {
  green: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-900/20 dark:text-emerald-300 dark:border-emerald-800',
  sky: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-900/20 dark:text-sky-300 dark:border-sky-800',
  amber: 'bg-amber-50 text-amber-800 border-amber-300 dark:bg-amber-900/25 dark:text-amber-300 dark:border-amber-700',
  red: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-900/25 dark:text-red-300 dark:border-red-800',
  violet: 'bg-violet-50 text-violet-700 border-violet-200 dark:bg-violet-900/20 dark:text-violet-300 dark:border-violet-800',
  gray: 'bg-neutral-100 text-neutral-600 border-neutral-200 dark:bg-neutral-800 dark:text-neutral-300 dark:border-neutral-700',
};
const DOTS = {
  green: 'bg-emerald-500',
  sky: 'bg-sky-500',
  amber: 'bg-amber-500',
  red: 'bg-red-500',
  violet: 'bg-violet-500',
  gray: 'bg-neutral-400 dark:bg-neutral-500',
};

/** The agent's state as a pill (console header, assessment page). With `to`, a link. */
const AgentStatusPill = ({ state, to, prefix = '', className = '', title }) => {
  const info = agentStateInfo(state);
  const body = (
    <>
      <span className="relative flex h-2 w-2 flex-shrink-0" aria-hidden>
        {info.pulse && <span className={`absolute inline-flex h-full w-full rounded-full opacity-60 animate-ping ${DOTS[info.tone]}`} />}
        <span className={`relative inline-flex h-2 w-2 rounded-full ${DOTS[info.tone]}`} />
      </span>
      <span className="whitespace-nowrap">{prefix}{info.label}</span>
    </>
  );
  const cls = `inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full border text-xs font-medium ${TONES[info.tone]} ${className}`;
  if (to) {
    return (
      <Link to={to} className={`${cls} hover:brightness-95 dark:hover:brightness-110 transition`} title={title || 'Open the agent console'}>
        {body}
      </Link>
    );
  }
  return <span className={cls} title={title} role="status">{body}</span>;
};

export default AgentStatusPill;
