import { useEffect, useRef, useState } from 'react';

/**
 * The "⋯" menus of the Agents tab and the panel: one for a session (and so
 * its lead), one for a worker. Each item is { label, onClick, hint?, tone?,
 * disabled?, title? }; null items are skipped, "-" draws a separator.
 */

const MoreIcon = () => (
  <svg className="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden>
    <circle cx="12" cy="12" r="1" /><circle cx="19" cy="12" r="1" /><circle cx="5" cy="12" r="1" />
  </svg>
);

export const ActionMenu = ({ label, items, align = 'right' }) => {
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

  const shown = items.filter(Boolean);
  return (
    <div className="relative flex-shrink-0" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex h-7 w-7 items-center justify-center rounded-md text-neutral-500 hover:bg-neutral-100 hover:text-neutral-800 dark:text-neutral-400 dark:hover:bg-neutral-700 dark:hover:text-neutral-100 ${open ? 'bg-neutral-100 dark:bg-neutral-700' : ''}`}
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
      >
        <MoreIcon />
      </button>
      {open && (
        <div role="menu" aria-label={label} className={`absolute ${align === 'right' ? 'right-0' : 'left-0'} top-full z-50 mt-1 w-64 rounded-lg border border-neutral-200 bg-white p-1 text-xs shadow-xl dark:border-neutral-700 dark:bg-neutral-800`}>
          {shown.map((item, i) => (item === '-' ? (
            <div key={`sep-${i}`} role="separator" className="my-1 h-px bg-neutral-200 dark:bg-neutral-700" />
          ) : (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              disabled={item.disabled}
              title={item.title}
              onClick={() => {
                setOpen(false);
                item.onClick?.();
              }}
              className={`flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left disabled:cursor-not-allowed disabled:opacity-40 ${item.tone === 'danger'
                ? 'text-red-700 hover:bg-red-50 dark:text-red-300 dark:hover:bg-red-950/40'
                : 'text-neutral-700 hover:bg-neutral-100 dark:text-neutral-200 dark:hover:bg-neutral-700'}`}
            >
              <span className="min-w-0 flex-1 truncate">{item.label}</span>
              {item.hint && <span className="flex-shrink-0 text-[10px] text-neutral-400 dark:text-neutral-500">{item.hint}</span>}
            </button>
          )))}
        </div>
      )}
    </div>
  );
};

/**
 * A session's menu. `actions`: functions for what the session can do now
 * (absent: the item is left out, or disabled with a reason in `why`).
 */
export const SessionMenu = ({ session, actions, why = {} }) => (
  <ActionMenu
    label={`Actions for the session ${session.title || session.id.slice(0, 8)}`}
    items={[
      actions.open && { label: 'Open in the panel', hint: '⌘J', onClick: actions.open },
      actions.fullScreen && { label: 'Open full screen', onClick: actions.fullScreen },
      { label: 'Continue in a terminal', hint: 'aida run', onClick: actions.terminal, disabled: !actions.terminal, title: why.terminal },
      '-',
      { label: 'Pause', hint: 'its next message resumes it', onClick: actions.pause, disabled: !actions.pause, title: why.pause },
      { label: 'Stop the session', onClick: actions.stop, disabled: !actions.stop, title: why.stop, tone: 'danger' },
      '-',
      { label: 'New session from this one', hint: 'copies its thread', onClick: actions.fork, disabled: !actions.fork, title: why.fork },
      actions.rename && { label: 'Rename…', onClick: actions.rename },
      actions.exportTranscript && { label: 'Export the transcript', onClick: actions.exportTranscript },
      actions.archive && { label: session.archived_at ? 'Unarchive' : 'Archive', onClick: actions.archive, disabled: actions.archiveDisabled, title: why.archive },
    ]}
  />
);

/** A worker's menu: its thread, its pending command, its commands, a new brief, stop it. */
export const WorkerMenu = ({ worker, actions, why = {} }) => (
  <ActionMenu
    label={`Actions for the worker ${worker.mission}`}
    items={[
      actions.show && { label: 'Show its thread', onClick: actions.show },
      actions.approve && { label: 'Approve its command', hint: 'A', onClick: actions.approve },
      '-',
      actions.commands && { label: 'Its commands', hint: worker.waitingApproval ? `${worker.commands || 0} + ${worker.waitingApproval} waiting` : String(worker.commands || 0), onClick: actions.commands },
      actions.relaunch && { label: 'Relaunch with a new brief…', onClick: actions.relaunch, title: 'Writes a message to the lead, which relaunches the mission' },
      { label: 'Stop this worker', onClick: actions.stop, disabled: !actions.stop, title: why.stop || 'Whatever it does next is refused: it ends and reports to the lead', tone: 'danger' },
    ]}
  />
);
