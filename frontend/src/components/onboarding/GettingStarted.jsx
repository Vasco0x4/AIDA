import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Check, ExternalLink, Loader2, Plus, AlertCircle } from '../icons';
import apiClient from '../../services/api';
import {
  getLlmSettings, listProviderModels, removeProviderKey, updateLlmSettings, updateProvider,
} from '../../services/llmService';
import OpenInTerminalButton from '../assessment/OpenInTerminalButton';
import { launchCommand } from '../../services/hostHelperService';
import { aiReady, pickAgentModel } from '../../utils/onboarding';

/**
 * First steps on a new AIDA, at the top of the dashboard until they are done:
 * connect an AI provider, create an assessment, launch the agent. Each step
 * does the whole job in one click (Settings › AI keeps every option).
 */

const DISMISS_KEY = 'aida.gettingStarted.dismissed';

// Where to get a key, and what one looks like.
const PROVIDERS = [
  { kind: 'anthropic', label: 'Anthropic', note: 'recommended', placeholder: 'sk-ant-…',
    keysUrl: 'https://console.anthropic.com/settings/keys' },
  { kind: 'openrouter', label: 'OpenRouter', placeholder: 'sk-or-…',
    keysUrl: 'https://openrouter.ai/keys' },
  { kind: 'deepinfra', label: 'DeepInfra', placeholder: 'Your DeepInfra API key',
    keysUrl: 'https://deepinfra.com/dash/api_keys' },
];

const errorText = (err, fallback) => err?.response?.data?.detail || err?.message || fallback;

const Step = ({ n, done, current, title, children }) => (
  <li className="flex gap-3">
    <div className={`flex-shrink-0 w-6 h-6 rounded-full flex items-center justify-center text-xs font-semibold ${
      done ? 'bg-green-600 text-white'
        : current ? 'bg-primary-600 text-white'
          : 'bg-neutral-200 dark:bg-neutral-700 text-neutral-500 dark:text-neutral-400'}`}>
      {done ? <Check className="w-3.5 h-3.5" /> : n}
    </div>
    <div className="flex-1 min-w-0">
      <p className={`text-sm font-semibold ${done || current
        ? 'text-neutral-900 dark:text-neutral-100' : 'text-neutral-400 dark:text-neutral-500'}`}>
        {title}
      </p>
      {children && <div className="mt-1.5">{children}</div>}
    </div>
  </li>
);

const ConnectAi = ({ settings, onConnected }) => {
  const [kind, setKind] = useState('anthropic');
  const [apiKey, setApiKey] = useState('');
  const [phase, setPhase] = useState('');
  const [error, setError] = useState(null);
  const provider = PROVIDERS.find((p) => p.kind === kind);
  const stored = settings?.providers?.find((p) => p.kind === kind);
  const canReuseKey = !!stored?.has_key && !apiKey.trim();

  const connect = async () => {
    setError(null);
    const newKey = apiKey.trim();
    try {
      if (newKey) {
        setPhase('Saving the key…');
        await updateProvider(kind, { api_key: newKey });
      }
      setPhase(`Checking the key with ${provider.label}…`);
      let models;
      try {
        models = await listProviderModels(kind);
      } catch (err) {
        // A refused key must not stay as "the" key.
        if (newKey) await removeProviderKey(kind).catch(() => {});
        throw new Error(`${provider.label} refused this key. Check it and paste it again. (${errorText(err, 'no answer')})`);
      }
      const model = stored?.agent_model || pickAgentModel(models);
      if (!model) throw new Error(`${provider.label} lists no model for this key: choose one in Settings › AI.`);
      setPhase('Turning it on…');
      if (!stored?.agent_model) await updateProvider(kind, { agent_model: model });
      await updateLlmSettings({ active_provider: kind });
      setApiKey('');
      onConnected(await getLlmSettings());
    } catch (err) {
      setError(errorText(err, 'Could not connect the AI'));
    } finally {
      setPhase('');
    }
  };

  return (
    <div className="space-y-2">
      <p className="text-xs text-neutral-600 dark:text-neutral-400">
        The agent thinks with an AI model you pay for with your own key. Pick a provider and paste the key:
      </p>
      <div className="flex flex-wrap gap-1.5">
        {PROVIDERS.map((p) => (
          <button key={p.kind} type="button" onClick={() => { setKind(p.kind); setError(null); }}
            className={`px-2.5 py-1 rounded-md text-xs font-medium border transition-colors ${kind === p.kind
              ? 'bg-primary-600 border-primary-600 text-white'
              : 'border-neutral-300 dark:border-neutral-600 text-neutral-700 dark:text-neutral-300 hover:border-neutral-400'}`}>
            {p.label}{p.note && <span className="opacity-75"> · {p.note}</span>}
          </button>
        ))}
      </div>
      <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); connect(); }}>
        <input type="password" autoComplete="off" spellCheck={false} value={apiKey}
          onChange={(e) => setApiKey(e.target.value)}
          placeholder={canReuseKey ? 'Key already saved: leave empty to use it' : provider.placeholder}
          aria-label={`${provider.label} API key`}
          className="flex-1 min-w-0 px-2.5 py-1.5 border border-neutral-300 dark:border-neutral-600 bg-white dark:bg-neutral-900 text-neutral-900 dark:text-neutral-100 rounded-md text-sm font-mono focus:outline-none focus:ring-2 focus:ring-primary-500" />
        <button type="submit" disabled={!!phase || (!apiKey.trim() && !canReuseKey)}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-primary-600 hover:bg-primary-700 rounded-md disabled:opacity-50 disabled:cursor-not-allowed">
          {phase ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : null}
          {phase ? 'Connecting…' : 'Connect'}
        </button>
      </form>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
        <a href={provider.keysUrl} target="_blank" rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-primary-600 dark:text-primary-400 hover:underline">
          Get a key from {provider.label} <ExternalLink className="w-3 h-3" />
        </a>
        <Link to="/settings?tab=ai" className="text-neutral-500 dark:text-neutral-400 hover:underline">
          Another provider or endpoint: Settings › AI
        </Link>
      </div>
      {phase && <p className="text-xs text-neutral-500 dark:text-neutral-400">{phase}</p>}
      {error && (
        <p className="flex items-start gap-1.5 text-xs text-red-600 dark:text-red-400">
          <AlertCircle className="w-3.5 h-3.5 mt-0.5 flex-shrink-0" /> <span>{error}</span>
        </p>
      )}
      <p className="text-[11px] text-neutral-400 dark:text-neutral-500">
        The key is stored encrypted on this AIDA and never shown again.
      </p>
    </div>
  );
};

const GettingStarted = ({ assessments, onCreateAssessment }) => {
  const [dismissed, setDismissed] = useState(() => localStorage.getItem(DISMISS_KEY) === '1');
  const [settings, setSettings] = useState(null);
  const [agentStarted, setAgentStarted] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const latest = [...(assessments || [])]
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0];

  const refresh = useCallback(async () => {
    try {
      setSettings(await getLlmSettings());
    } catch {
      setSettings(null);
    }
    if (latest?.id) {
      try {
        const { data } = await apiClient.get(`/assessments/${latest.id}/agent/sessions`);
        setAgentStarted((data?.sessions || []).length > 0);
      } catch {
        setAgentStarted(false);
      }
    }
    setLoaded(true);
  }, [latest?.id]);

  useEffect(() => {
    if (dismissed) return undefined;
    refresh();
    // Back from the terminal: see whether the agent was launched.
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
  }, [dismissed, refresh]);

  if (dismissed || !loaded) return null;

  const step1 = aiReady(settings);
  const step2 = !!latest;
  const step3 = step2 && agentStarted;
  if (step1 && step2 && step3) return null;

  const active = settings?.providers?.find((p) => p.kind === settings.active_provider);
  const dismiss = () => {
    localStorage.setItem(DISMISS_KEY, '1');
    setDismissed(true);
  };

  return (
    <section aria-label="Getting started"
      className="bg-white dark:bg-neutral-800 border-2 border-primary-200 dark:border-primary-900 rounded-lg p-5">
      <div className="flex items-start justify-between gap-4 mb-4">
        <div>
          <h2 className="text-base font-semibold text-neutral-900 dark:text-neutral-100">Get started in 3 steps</h2>
          <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-0.5">
            About two minutes. This guide goes away once it&apos;s done.
          </p>
        </div>
        <button type="button" onClick={dismiss}
          className="text-xs text-neutral-400 hover:text-neutral-600 dark:hover:text-neutral-300">
          Hide this guide
        </button>
      </div>

      <ol className="space-y-4">
        <Step n={1} done={step1} current={!step1} title="Connect your AI">
          {step1 ? (
            <p className="text-xs text-neutral-600 dark:text-neutral-400">
              Connected: <span className="font-medium">{active?.label || active?.kind}</span>, model{' '}
              <span className="font-mono">{active?.agent_model}</span>.{' '}
              <Link to="/settings?tab=ai" className="text-primary-600 dark:text-primary-400 hover:underline">Change</Link>
            </p>
          ) : (
            <ConnectAi settings={settings} onConnected={setSettings} />
          )}
        </Step>

        <Step n={2} done={step2} current={step1 && !step2} title="Create your first assessment">
          {step2 ? (
            <p className="text-xs text-neutral-600 dark:text-neutral-400">
              <Link to={`/assessments/${latest.id}`} className="font-medium hover:underline">{latest.name}</Link> is ready.
            </p>
          ) : step1 && (
            <div className="space-y-2">
              <p className="text-xs text-neutral-600 dark:text-neutral-400">
                Pick what you test (web app, API, AI chatbot…), give it a name and the target you are allowed to test.
              </p>
              <button type="button" onClick={onCreateAssessment}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-primary-600 hover:bg-primary-700 rounded-md">
                <Plus className="w-3.5 h-3.5" /> New assessment
              </button>
            </div>
          )}
        </Step>

        <Step n={3} done={step3} current={step1 && step2 && !step3} title="Launch the agent">
          {step1 && step2 && !step3 && (
            <div className="space-y-2">
              <p className="text-xs text-neutral-600 dark:text-neutral-400">
                A terminal opens with the agent working on <span className="font-medium">{latest.name}</span>.
                Tell it what to test there: it works on its own inside the assessment&apos;s container and records what it finds here.
              </p>
              <div className="flex">
                <OpenInTerminalButton assessmentName={latest.name} containerName={latest.container_name} align="left" />
              </div>
              <p className="text-[11px] text-neutral-400 dark:text-neutral-500">
                Using AIDA from another machine? Run <span className="font-mono">{launchCommand(latest.name, 'agent')}</span> where AIDA runs.
              </p>
            </div>
          )}
        </Step>
      </ol>
    </section>
  );
};

export default GettingStarted;
