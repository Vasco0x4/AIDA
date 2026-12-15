import { useEffect, useRef, useState } from 'react';
import { AlertTriangle, Check, Copy, Terminal } from '../icons';
import { canLaunchOnHost, launchAidaOnHost, launchCommand } from '../../services/hostHelperService';

/**
 * The assessment's agent: one button. The host helper (tools/helper.py,
 * started by `aida start`) opens a terminal running `aida run "<assessment>"`,
 * which lists the assessment's sessions and runs Claude Code in the
 * assessment's own container, one tmux session per agent session. When the
 * helper can't, the command is shown to copy.
 *
 * Agents work in AIDA's own workspaces: an assessment in an Exegol container
 * is first moved to aida-pentest (onChangeContainer opens that dialog).
 * align: which edge of the button its popovers line up with.
 */
const OpenInTerminalButton = ({ assessmentName, containerName, onChangeContainer, align = 'right' }) => {
  const edge = align === 'left' ? 'left-0' : 'right-0';
  const [state, setState] = useState('idle'); // idle | opening | opened | manual | exegol
  const inExegol = (containerName || '').startsWith('exegol-');
  const [error, setError] = useState(null);
  const [copied, setCopied] = useState(false);
  const ref = useRef(null);
  const command = launchCommand(assessmentName, 'agent');

  useEffect(() => {
    if (state === 'idle' || state === 'opening') return undefined;
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target)) setState('idle');
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setState('idle');
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [state]);

  const open = async () => {
    setError(null);
    if (inExegol) {
      setState('exegol');
      return;
    }
    if (!canLaunchOnHost(assessmentName)) {
      setError('This name can’t be opened from the browser.');
      setState('manual');
      return;
    }
    setState('opening');
    try {
      const data = await launchAidaOnHost(assessmentName, 'agent');
      if (data.success) {
        setState('opened');
        return;
      }
      setError(data.error || 'Could not open a terminal.');
    } catch (e) {
      const detail = e.response?.data?.error;
      setError(detail ? `Could not open a terminal: ${detail}.` : 'The AIDA helper did not answer.');
    }
    setState('manual');
  };

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // No clipboard (plain http from another machine): the command stays selectable.
    }
  };

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={open}
        disabled={state === 'opening'}
        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-primary-600 hover:bg-primary-700 border border-primary-600 rounded-md transition-colors disabled:opacity-60"
        title={`Run Claude Code on this assessment in a terminal: ${command}`}
      >
        <Terminal className="w-3.5 h-3.5" />
        <span>{state === 'opening' ? 'Opening…' : 'Open in terminal'}</span>
      </button>

      {state === 'opened' && (
        <div role="status" className={`absolute ${edge} top-full mt-2 w-80 flex items-start gap-2 p-3 rounded-lg shadow-xl border border-green-200 dark:border-green-800 bg-green-50 dark:bg-green-900/30 text-xs text-green-800 dark:text-green-300 z-50`}>
          <Check className="w-4 h-4 flex-shrink-0" />
          <span>
            Terminal opened. Pick a session or start a new one there. <kbd className="font-mono">Ctrl-b d</kbd> detaches:
            Claude keeps working, and this button opens it again.
          </span>
        </div>
      )}

      {state === 'exegol' && (
        <div role="dialog" aria-label="Open in terminal" className={`absolute ${edge} top-full mt-2 w-96 p-3 rounded-lg shadow-xl border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-900/30 text-xs text-amber-800 dark:text-amber-300 z-50`}>
          <p className="flex items-start gap-1.5">
            <AlertTriangle className="w-3.5 h-3.5 mt-0.5 flex-shrink-0" />
            <span>
              This assessment&apos;s workspace is in the Exegol container <span className="font-mono">{containerName}</span>.
              The agent works in AIDA&apos;s own workspaces: move the assessment to aida-pentest first
              (the files already in Exegol are not copied).
            </span>
          </p>
          {onChangeContainer && (
            <button
              type="button"
              onClick={() => { setState('idle'); onChangeContainer(); }}
              className="mt-2 px-2.5 py-1 rounded-md font-medium text-white bg-amber-600 hover:bg-amber-700"
            >
              Change container…
            </button>
          )}
        </div>
      )}

      {state === 'manual' && (
        <div role="dialog" aria-label="Open in terminal" className={`absolute ${edge} top-full mt-2 w-96 p-3 rounded-lg shadow-xl border border-neutral-200 dark:border-neutral-700 bg-white dark:bg-neutral-800 z-50`}>
          {error && (
            <p className="mb-2 flex items-start gap-1.5 text-xs text-amber-700 dark:text-amber-400">
              <AlertTriangle className="w-3.5 h-3.5 mt-0.5 flex-shrink-0" />
              <span>{error}</span>
            </p>
          )}
          <p className="mb-1.5 text-[11px] text-neutral-600 dark:text-neutral-300">
            Run this in a terminal on the machine running AIDA:
          </p>
          <div className="relative">
            <pre className="text-[11px] font-mono bg-neutral-900 text-green-400 pl-3 pr-8 py-2 rounded-lg overflow-x-auto select-all">{command}</pre>
            <button
              type="button"
              onClick={copy}
              className="absolute top-1 right-1 p-1 rounded bg-neutral-700 hover:bg-neutral-600"
              title="Copy command"
              aria-label="Copy command"
            >
              {copied ? <Check className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3 text-neutral-400" />}
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export default OpenInTerminalButton;
