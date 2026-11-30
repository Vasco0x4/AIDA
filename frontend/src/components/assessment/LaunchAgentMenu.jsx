import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Bot, Play, Terminal } from '../icons';
import { useHostLaunch } from '../../hooks/useHostLaunch';
import TerminalLaunch, { CommandLine } from '../agent/TerminalLaunch';

/**
 * "Launch agent" button of the assessment page. Three ways to run an agent
 * on this assessment:
 *  - Open console: the agent console (/assessments/:id/agent), where the
 *    agent runs in the assessment's own container and is followed and
 *    approved from the web;
 *  - Open in terminal: the host helper (tools/helper.py, started by
 *    `aida start`) opens a terminal running `aida run "<assessment>"`, or the
 *    command is shown to copy when it can't;
 *  - legacy: an AI CLI installed on this machine (`aida --assessment`).
 */
const LaunchAgentMenu = ({ assessmentId, assessmentName, onOpenPanel = null }) => {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  const host = useHostLaunch(assessmentName, open);
  const { resetResult } = host;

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

  const toggle = () => {
    // Start fresh each time: a previous success would hide the buttons.
    if (!open) resetResult();
    setOpen(!open);
  };

  return (
    <div className="relative" ref={ref}>
      {onOpenPanel ? (
        <button
          onClick={toggle}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium text-neutral-700 dark:text-neutral-300 bg-neutral-50 dark:bg-neutral-700/50 border border-neutral-200 dark:border-neutral-600 hover:bg-neutral-100 dark:hover:bg-neutral-700 rounded-md transition-colors"
          title="Run the agent in a terminal, or an AI CLI of this machine"
          aria-haspopup="dialog"
          aria-expanded={open}
        >
          <Terminal className="w-3.5 h-3.5" />
          <span>Terminal</span>
        </button>
      ) : (
        <button
          onClick={toggle}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-primary-600 hover:bg-primary-700 border border-primary-600 rounded-md transition-colors"
          title="Run an agent on this assessment, inside its own container"
          aria-haspopup="dialog"
          aria-expanded={open}
        >
          <Play className="w-3.5 h-3.5" />
          <span>Launch agent</span>
        </button>
      )}

      {open && (
        <div role="dialog" aria-label="Launch agent" className="absolute right-0 top-full mt-2 w-96 bg-white dark:bg-neutral-800 rounded-lg shadow-xl border border-neutral-200 dark:border-neutral-700 p-4 z-50">
          <h4 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Launch agent</h4>
          <p className="mt-1 mb-3 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
            The agent runs inside this assessment&apos;s own container and only sees this assessment.
          </p>

          {assessmentId && onOpenPanel && (
            <>
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  onOpenPanel();
                }}
                className="w-full flex items-center justify-center gap-2 px-4 py-2.5 bg-primary-600 hover:bg-primary-700 text-white rounded-lg text-sm font-medium transition-colors"
              >
                <Bot className="w-4 h-4" />
                Open the agent panel
              </button>
              <p className="mt-1.5 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
                Beside this page (⌘J), or <Link to={`/assessments/${assessmentId}/agent`} onClick={() => setOpen(false)} className="text-primary-700 hover:underline dark:text-primary-400">full screen</Link>. Several sessions may run at once.
              </p>
            </>
          )}
          {assessmentId && !onOpenPanel && (
            <>
              <Link
                to={`/assessments/${assessmentId}/agent`}
                onClick={() => setOpen(false)}
                className="w-full flex items-center justify-center gap-2 px-4 py-2.5 bg-primary-600 hover:bg-primary-700 text-white rounded-lg text-sm font-medium transition-colors"
              >
                <Bot className="w-4 h-4" />
                Open console
              </Link>
              <p className="mt-1.5 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
                Start and follow the agent from the web, and approve its commands in the thread.
              </p>
            </>
          )}

          <div className="mt-3 pt-3 border-t border-neutral-200 dark:border-neutral-700">
            <div className="text-xs font-medium text-neutral-800 dark:text-neutral-200 mb-0.5">Open in terminal</div>
            <p className="mb-2 text-[11px] leading-snug text-neutral-500 dark:text-neutral-400">
              Claude Code in a terminal (<code className="font-mono">aida run</code>), on the same container and session:
              the console shows it in the terminal until you quit Claude or take it back. The first launch asks you to log in to AIDA.
            </p>
            <TerminalLaunch host={host} />
          </div>

          {/* AI CLI installed on this machine */}
          <details className="mt-3 pt-3 border-t border-neutral-200 dark:border-neutral-700 group">
            <summary className="text-[11px] text-neutral-600 dark:text-neutral-300 cursor-pointer select-none">
              Use an AI CLI on this machine instead (Codex, Kimi, Qwen…)
            </summary>
            <div className="mt-2 space-y-2">
              <CommandLine command={host.cliCommand} />
              {host.canOpenTerminal && (
                <button
                  onClick={() => host.launch('cli')}
                  disabled={host.launching !== null}
                  className="text-[11px] text-primary-600 dark:text-primary-400 hover:underline disabled:opacity-50"
                >
                  {host.launching === 'cli' ? 'Opening terminal…' : 'Open in terminal'}
                </button>
              )}
              {host.result?.mode === 'cli' && (
                <p className={`text-[11px] ${host.result.type === 'success' ? 'text-green-600 dark:text-green-400' : 'text-red-600 dark:text-red-400'}`}>
                  {host.result.type === 'success' ? 'Terminal opened.' : host.result.text}
                </p>
              )}
            </div>
          </details>

          <p className="mt-3 text-[10px] text-neutral-500 dark:text-neutral-400">
            Commands requiring approval appear in the console and on the <strong>Commands</strong> page.
          </p>
        </div>
      )}
    </div>
  );
};

export default LaunchAgentMenu;
