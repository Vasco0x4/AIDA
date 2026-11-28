import { useState } from 'react';
import { AlertTriangle, Check, Copy, Terminal } from '../icons';

/** A command to copy (from LaunchAgentMenu). */
export const CommandLine = ({ command }) => {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard unavailable (plain http from another machine): the
      // command stays selectable.
    }
  };
  return (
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
  );
};

/**
 * "Open in terminal" (aida run): the helper opens the terminal, or the
 * command is shown to copy. `host` comes from useHostLaunch().
 */
const TerminalLaunch = ({ host, buttonClassName = '' }) => {
  if (host.result?.type === 'success' && host.result.mode === 'agent') {
    return (
      <div className="flex items-start gap-2 px-3 py-2.5 rounded-lg bg-green-50 dark:bg-green-900/20 text-green-700 dark:text-green-400 text-xs">
        <Check className="w-4 h-4 flex-shrink-0" />
        <span>
          Terminal opened with the agent. Detach with <kbd className="font-mono">Ctrl-b d</kbd>: it keeps working,
          and Open in terminal re-attaches.
        </span>
      </div>
    );
  }
  return (
    <>
      {host.canOpenTerminal && (
        <button
          type="button"
          onClick={() => host.launch('agent')}
          disabled={host.launching !== null}
          className={buttonClassName || 'w-full flex items-center justify-center gap-2 px-4 py-2 rounded-lg text-sm font-medium border border-neutral-300 dark:border-neutral-600 bg-white dark:bg-neutral-800 text-neutral-800 dark:text-neutral-100 hover:bg-neutral-50 dark:hover:bg-neutral-700 transition-colors disabled:opacity-50'}
        >
          <Terminal className="w-4 h-4" />
          {host.launching === 'agent' ? 'Opening terminal…' : 'Open in terminal'}
        </button>
      )}

      {host.result?.type === 'error' && host.result.mode === 'agent' && (
        <div className="mt-2 flex items-start gap-1.5 px-2.5 py-1.5 rounded text-xs bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-400">
          <AlertTriangle className="w-3 h-3 mt-0.5 flex-shrink-0" />
          <span>{host.result.text}</span>
        </div>
      )}

      <div className={host.canOpenTerminal ? 'mt-3' : ''}>
        <p className="text-[10px] text-neutral-500 dark:text-neutral-400 mb-1.5">
          {host.helperUp === null && 'Checking for the AIDA helper…'}
          {host.helperUp === true && !host.launchable && 'This name can’t be opened from the browser. Run in a terminal:'}
          {host.helperUp === true && host.launchable && 'Or run it yourself:'}
          {host.helperUp === false && 'Run this in a terminal on the machine running AIDA:'}
        </p>
        <CommandLine command={host.agentCommand} />
      </div>
    </>
  );
};

export default TerminalLaunch;
