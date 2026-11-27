import { useId, useRef, useState } from 'react';
import { CornerDownLeft, RotateCcw, Send, X } from '../icons';
import { COMPOSER_SHORTCUTS } from './composerShortcuts';

const PLACEHOLDER = {
  running: 'Message the agent. It reads it at its next step.',
  idle: 'Message the agent. It starts a new turn.',
  start: 'Tell the agent what to test. It starts in this assessment’s container.',
  resume: 'Write a message to resume this session.',
};

/**
 * Where the operator writes to the agent (after the SaaS kit's Composer).
 * Enter sends, Shift+Enter breaks the line. Shortcuts fill the box.
 *
 * `mode`: "message" | "start" | "resume" | null (null: disabled, `disabledNote` says why).
 */
const AgentComposer = ({
  mode,
  running = false,
  disabledNote = null,
  resumeLabel = null,
  onCancelResume = null,
  allowNewSession = false,
  newSession = false,
  onToggleNewSession = null,
  onSend,
  shortcuts = COMPOSER_SHORTCUTS,
}) => {
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const id = useId();
  const box = useRef(null);
  const disabled = !mode;
  const effective = newSession ? 'start' : mode;

  const send = async () => {
    const body = text.trim();
    if (!body || busy || disabled) return;
    setBusy(true);
    setError(null);
    try {
      await onSend(body, effective);
      setText('');
    } catch (e) {
      setError(e?.message || 'That didn’t go through. Try again.');
    } finally {
      setBusy(false);
    }
  };

  const applyShortcut = (s) => {
    setText((t) => (t.trim() ? `${t.replace(/\s+$/, '')}\n${s.text}` : s.text));
    setError(null);
    box.current?.focus();
  };

  const placeholder = disabled
    ? ''
    : effective === 'start' ? PLACEHOLDER.start
      : effective === 'resume' ? PLACEHOLDER.resume
        : running ? PLACEHOLDER.running : PLACEHOLDER.idle;
  const sendLabel = effective === 'start' ? 'Start' : effective === 'resume' ? 'Resume' : 'Send';
  const rows = Math.min(8, Math.max(2, text.split('\n').length));

  return (
    <div className="border-t border-neutral-200 bg-white px-4 py-3 sm:px-6 dark:border-neutral-700 dark:bg-neutral-800">
      <div className="mx-auto max-w-3xl space-y-2">
        {resumeLabel && (
          <div className="flex items-center gap-2 text-xs text-neutral-600 dark:text-neutral-300">
            <RotateCcw className="w-3.5 h-3.5" aria-hidden />
            <span>Resuming {resumeLabel}</span>
            {onCancelResume && (
              <button type="button" onClick={onCancelResume} className="ml-1 inline-flex items-center rounded p-0.5 text-neutral-400 hover:text-neutral-700 dark:hover:text-neutral-100" aria-label="Back to the latest session">
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}

        {disabled && disabledNote ? (
          <div className="rounded-lg border border-dashed border-neutral-300 px-3 py-3 text-sm text-neutral-500 dark:border-neutral-600 dark:text-neutral-400">
            {disabledNote}
          </div>
        ) : (
          <div className="rounded-lg border border-neutral-300 bg-white focus-within:border-primary-500 focus-within:ring-2 focus-within:ring-primary-100 dark:focus-within:ring-primary-900 dark:border-neutral-600 dark:bg-neutral-900">
            <label htmlFor={id} className="sr-only">{placeholder || 'Message the agent'}</label>
            <textarea
              id={id}
              ref={box}
              value={text}
              rows={rows}
              disabled={disabled || busy}
              placeholder={placeholder}
              onChange={(e) => {
                setText(e.target.value);
                setError(null);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  send();
                }
              }}
              className="block w-full resize-none rounded-lg bg-transparent px-3 py-2.5 text-sm leading-relaxed text-neutral-900 placeholder:text-neutral-400 focus:outline-none disabled:opacity-60 dark:text-neutral-100 dark:placeholder:text-neutral-500"
            />
            <div className="flex flex-wrap items-center gap-2 px-2 pb-2">
              <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                {shortcuts.map((s) => (
                  <button
                    key={s.label}
                    type="button"
                    onClick={() => applyShortcut(s)}
                    disabled={disabled || busy}
                    className="rounded-full border border-neutral-200 px-2.5 py-0.5 text-xs text-neutral-600 hover:border-neutral-300 hover:bg-neutral-50 disabled:opacity-50 dark:border-neutral-600 dark:text-neutral-300 dark:hover:bg-neutral-800"
                    title={s.text}
                  >
                    {s.label}
                  </button>
                ))}
              </div>
              {allowNewSession && (
                <label className="flex items-center gap-1.5 text-xs text-neutral-600 dark:text-neutral-300">
                  <input type="checkbox" checked={newSession} onChange={(e) => onToggleNewSession?.(e.target.checked)} className="rounded border-neutral-300 text-primary-600 focus:ring-primary-500 dark:border-neutral-600 dark:bg-neutral-800" />
                  New session
                </label>
              )}
              <button
                type="button"
                onClick={send}
                disabled={disabled || busy || !text.trim()}
                className="inline-flex items-center gap-1.5 rounded-md border border-neutral-300 bg-white px-3 py-1.5 text-sm font-medium text-neutral-800 hover:bg-neutral-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-neutral-600 dark:bg-neutral-800 dark:text-neutral-100 dark:hover:bg-neutral-700"
              >
                {effective === 'resume' ? <RotateCcw className="w-3.5 h-3.5" aria-hidden /> : <Send className="w-3.5 h-3.5" aria-hidden />}
                {busy ? (effective === 'message' ? 'Sending…' : 'Starting…') : sendLabel}
              </button>
            </div>
          </div>
        )}

        {error && <p role="alert" className="text-xs text-red-600 dark:text-red-400">{error}</p>}
        {!disabled && !error && (
          <p className="flex items-center gap-1 text-[11px] text-neutral-400 dark:text-neutral-500">
            <CornerDownLeft className="w-3 h-3" aria-hidden />
            Enter to {sendLabel.toLowerCase()} · Shift+Enter for a new line
          </p>
        )}
      </div>
    </div>
  );
};

export default AgentComposer;
