import { useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle,
  Cpu,
  Key,
  Lock,
  Play,
  RefreshCw,
  Save,
  Shield,
  Trash2,
  XCircle,
} from '../icons';
import Badge from '../common/Badge';
import { useAuth } from '../../contexts/AuthContext';
import {
  getLlmSettings,
  getUsageSummary,
  listProviderModels,
  removeProviderKey,
  testProvider,
  updateLlmSettings,
  updateProvider,
} from '../../services/llmService';

const MODEL_ROLES = [
  { key: 'agent_model', label: 'Agents', help: 'Runs the pentest agents in the assessment containers.' },
  { key: 'retest_model', label: 'Retest', help: 'Short runs that retest one finding. A cheaper model is fine.' },
  { key: 'assistant_model', label: 'Assistant', help: 'The AIDA chat assistant.' },
];

const CARD = 'bg-white dark:bg-neutral-800 border border-neutral-200 dark:border-neutral-700 rounded-lg p-4';
const FIELD = 'px-2 py-1.5 border border-neutral-300 dark:border-neutral-600 bg-white dark:bg-neutral-900 text-neutral-900 dark:text-neutral-100 rounded text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent';
const INPUT = `w-full ${FIELD}`;
const BUTTON = 'px-3 py-1.5 bg-primary-600 text-white rounded text-xs font-medium hover:bg-primary-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-1';
const BUTTON_GHOST = 'px-3 py-1.5 rounded text-xs font-medium border border-neutral-300 dark:border-neutral-600 text-neutral-700 dark:text-neutral-200 hover:border-neutral-400 dark:hover:border-neutral-500 transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center gap-1';

const isClaudeModel = (model) => /claude|anthropic/i.test(model || '');

function formatUsd(value) {
  if (value === null || value === undefined) return '—';
  if (value > 0 && value < 0.0001) return '< $0.0001';
  if (value > 0 && value < 0.01) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(2)}`;
}

function formatPrice(price) {
  if (!price) return null;
  const sources = { anthropic: 'Anthropic pricing', openrouter: 'OpenRouter pricing', manual: 'manual price' };
  return `$${price.input} in / $${price.output} out per MTok · ${sources[price.source] || price.source}`;
}

function formFromProvider(provider) {
  const prices = {};
  Object.entries(provider?.manual_prices || {}).forEach(([model, p]) => {
    prices[model] = { input: String(p.input ?? ''), output: String(p.output ?? '') };
  });
  return {
    agent_model: provider?.agent_model || '',
    retest_model: provider?.retest_model || '',
    assistant_model: provider?.assistant_model || '',
    base_url: provider?.base_url || '',
    auth_type: provider?.auth_type || 'bearer',
    manual_prices: prices,
  };
}

const STATUS_BADGE = {
  ok: { variant: 'success', Icon: CheckCircle },
  warn: { variant: 'warning', Icon: AlertTriangle },
  fail: { variant: 'error', Icon: XCircle },
};

function TestBadges({ result }) {
  if (!result) return null;
  return (
    <div className="mt-3 space-y-2">
      <div className="flex flex-wrap gap-2">
        {result.checks.map((check) => {
          const { variant, Icon } = STATUS_BADGE[check.status] || STATUS_BADGE.warn;
          return (
            <Badge key={check.id} variant={variant} size="sm" className="gap-1">
              <span title={check.detail} className="inline-flex items-center gap-1">
                <Icon className="w-3 h-3" />
                {check.label}
              </span>
            </Badge>
          );
        })}
      </div>
      <ul className="text-xs text-neutral-500 dark:text-neutral-400 space-y-0.5">
        {result.checks.map((check) => (
          <li key={check.id}>
            <span className="font-medium text-neutral-700 dark:text-neutral-300">{check.label}:</span> {check.detail}
          </li>
        ))}
      </ul>
      <p className="text-xs text-neutral-500 dark:text-neutral-400">
        Tested <code className="font-mono">{result.model}</code>
        {result.tested_at && ` on ${new Date(result.tested_at).toLocaleString()}`}
        {result.cost_usd !== null && result.cost_usd !== undefined && ` · cost ${formatUsd(result.cost_usd)}`}
      </p>
    </div>
  );
}

function Message({ message }) {
  if (!message) return null;
  return (
    <div className={`mt-2 p-2 rounded text-xs flex items-center gap-1.5 ${message.type === 'success'
      ? 'bg-green-50 dark:bg-green-900/20 text-green-700 dark:text-green-300'
      : 'bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-300'}`}>
      {message.type === 'success' ? <CheckCircle className="w-3 h-3 flex-shrink-0" /> : <AlertCircle className="w-3 h-3 flex-shrink-0" />}
      <span>{message.text}</span>
    </div>
  );
}

function AiSettingsSection() {
  const { user } = useAuth();
  const isAdmin = user?.role === 'admin';
  const [settings, setSettings] = useState(null);
  const [selected, setSelected] = useState(null);
  const [form, setForm] = useState(formFromProvider(null));
  const [apiKey, setApiKey] = useState('');
  const [modelLists, setModelLists] = useState({});
  const [loadingModels, setLoadingModels] = useState(false);
  const [testModel, setTestModel] = useState('');
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [budget, setBudget] = useState({ usd: '', tokens: '' });
  const [usage, setUsage] = useState([]);
  const [busy, setBusy] = useState('');
  const [messages, setMessages] = useState({});

  const provider = useMemo(
    () => settings?.providers.find((p) => p.kind === selected) || null,
    [settings, selected],
  );

  const flash = (section, type, text) => {
    setMessages((m) => ({ ...m, [section]: { type, text } }));
    setTimeout(() => setMessages((m) => ({ ...m, [section]: null })), type === 'success' ? 3000 : 6000);
  };
  const errorText = (err, fallback) => err.response?.data?.detail || fallback;

  const applySettings = (data, keepSelection = true) => {
    setSettings(data);
    setBudget({ usd: String(data.default_budget_usd), tokens: String(data.default_budget_tokens) });
    const kind = keepSelection && selected ? selected : (data.active_provider || 'anthropic');
    setSelected(kind);
    const p = data.providers.find((x) => x.kind === kind);
    setForm(formFromProvider(p));
  };

  useEffect(() => {
    if (!isAdmin) return;
    (async () => {
      try {
        applySettings(await getLlmSettings(), false);
        setUsage(await getUsageSummary());
      } catch (err) {
        flash('provider', 'error', errorText(err, 'Failed to load the AI settings'));
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isAdmin]);

  const selectProvider = (kind) => {
    setSelected(kind);
    setApiKey('');
    setTestResult(null);
    setTestModel('');
    setForm(formFromProvider(settings.providers.find((p) => p.kind === kind)));
  };

  const loadModels = async (kind = selected) => {
    setLoadingModels(true);
    try {
      const models = await listProviderModels(kind);
      setModelLists((lists) => ({ ...lists, [kind]: models }));
      flash('models', 'success', `${models.length} models available from ${provider?.label || kind}`);
    } catch (err) {
      flash('models', 'error', errorText(err, 'Could not list the models'));
    } finally {
      setLoadingModels(false);
    }
  };

  const saveKey = async () => {
    if (!apiKey.trim()) return;
    setBusy('key');
    try {
      const body = { api_key: apiKey.trim() };
      if (selected === 'custom') Object.assign(body, { base_url: form.base_url, auth_type: form.auth_type });
      applySettings(await updateProvider(selected, body));
      setApiKey('');
      setTestResult(null);
      flash('provider', 'success', 'Key saved. It is encrypted and never shown again.');
      loadModels(selected);
    } catch (err) {
      flash('provider', 'error', errorText(err, 'Failed to save the key'));
    } finally {
      setBusy('');
    }
  };

  const deleteKey = async () => {
    if (!window.confirm(`Remove the ${provider.label} key? Agents using this provider will stop.`)) return;
    setBusy('key');
    try {
      applySettings(await removeProviderKey(selected));
      setTestResult(null);
      flash('provider', 'success', 'Key removed');
    } catch (err) {
      flash('provider', 'error', errorText(err, 'Failed to remove the key'));
    } finally {
      setBusy('');
    }
  };

  const activate = async () => {
    setBusy('activate');
    try {
      applySettings(await updateLlmSettings({ active_provider: selected }));
      flash('provider', 'success', `${provider.label} is now the active provider`);
    } catch (err) {
      flash('provider', 'error', errorText(err, 'Failed to switch provider'));
    } finally {
      setBusy('');
    }
  };

  // Models without an automatic price get manual price fields.
  const pricedModels = MODEL_ROLES.map((r) => form[r.key]).filter(Boolean);
  const needsManualPrice = (model) => {
    const price = provider?.model_prices?.[model];
    return !price || price.source === 'manual';
  };

  const saveModels = async () => {
    setBusy('models');
    try {
      const manual = {};
      Object.entries(form.manual_prices).forEach(([model, p]) => {
        const input = parseFloat(p.input);
        const output = parseFloat(p.output);
        if (model && !Number.isNaN(input) && !Number.isNaN(output)) manual[model] = { input, output };
      });
      const body = {
        agent_model: form.agent_model.trim() || null,
        retest_model: form.retest_model.trim() || null,
        assistant_model: form.assistant_model.trim() || null,
        manual_prices: manual,
      };
      if (selected === 'custom') Object.assign(body, { base_url: form.base_url, auth_type: form.auth_type });
      applySettings(await updateProvider(selected, body));
      flash('models', 'success', 'Models saved');
    } catch (err) {
      flash('models', 'error', errorText(err, 'Failed to save the models'));
    } finally {
      setBusy('');
    }
  };

  const runTest = async () => {
    setTesting(true);
    setTestResult(null);
    try {
      const result = await testProvider(selected, testModel || undefined);
      setTestResult(result);
      applySettings(await getLlmSettings());
      setUsage(await getUsageSummary());
    } catch (err) {
      flash('test', 'error', errorText(err, 'The test could not run'));
    } finally {
      setTesting(false);
    }
  };

  const saveBudget = async () => {
    const usd = parseFloat(budget.usd);
    const tokens = parseInt(budget.tokens, 10);
    if (Number.isNaN(usd) || usd < 0 || Number.isNaN(tokens) || tokens < 0) {
      flash('budget', 'error', 'Enter a budget in dollars and a token cap (0 or more)');
      return;
    }
    setBusy('budget');
    try {
      applySettings(await updateLlmSettings({ default_budget_usd: usd, default_budget_tokens: tokens }));
      flash('budget', 'success', 'Budget saved');
    } catch (err) {
      flash('budget', 'error', errorText(err, 'Failed to save the budget'));
    } finally {
      setBusy('');
    }
  };

  if (!isAdmin) {
    return (
      <div className={`${CARD} flex items-start gap-2`}>
        <Lock className="w-4 h-4 text-neutral-500 mt-0.5" />
        <p className="text-sm text-neutral-700 dark:text-neutral-300">
          Only administrators can change the AI provider, its key and the budgets.
        </p>
      </div>
    );
  }
  if (!settings || !provider) {
    return (
      <div className="flex items-center gap-2 text-sm text-neutral-500">
        <RefreshCw className="w-4 h-4 animate-spin" /> Loading AI settings
        <Message message={messages.provider} />
      </div>
    );
  }

  const isActive = settings.active_provider === provider.kind;
  const models = modelLists[provider.kind] || [];
  const datalistId = `llm-models-${provider.kind}`;
  const savedTest = testResult || provider.last_test;
  const modelsDirty = MODEL_ROLES.some((r) => (form[r.key] || '') !== (provider[r.key] || ''));

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100 mb-1 flex items-center gap-2">
          <Cpu className="w-4 h-4" /> AI provider
        </h2>
        <p className="text-xs text-neutral-500 dark:text-neutral-400">
          Agents run as Claude Agent inside each assessment&apos;s container. Their model calls go through the
          AIDA gateway, which adds your provider key on the way out: the key stays in the backend, encrypted,
          and never enters a container.
        </p>
      </div>

      {/* Provider choice */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
        {settings.providers.map((p) => (
          <button
            key={p.kind}
            onClick={() => selectProvider(p.kind)}
            className={`text-left p-3 rounded-lg border transition-colors ${p.kind === selected
              ? 'border-primary-500 bg-primary-100/50 dark:bg-primary-900/20'
              : 'border-neutral-200 dark:border-neutral-700 hover:border-neutral-300 dark:hover:border-neutral-600 bg-white dark:bg-neutral-800'}`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium text-neutral-900 dark:text-neutral-100">{p.label}</span>
              {settings.active_provider === p.kind && <Badge variant="success" size="sm">Active</Badge>}
            </div>
            <div className="mt-1 text-xs text-neutral-500 dark:text-neutral-400 flex items-center gap-1">
              <Key className="w-3 h-3" /> {p.has_key ? 'Key saved' : 'No key'}
            </div>
          </button>
        ))}
      </div>

      {/* Endpoint and key */}
      <div className={CARD}>
        <div className="flex items-start justify-between gap-4">
          <div>
            <h3 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">{provider.label}</h3>
            <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-0.5">{provider.description}</p>
          </div>
          {!isActive && (
            <button onClick={activate} disabled={busy === 'activate' || !provider.has_key} className={BUTTON}
              title={provider.has_key ? '' : 'Save a key first'}>
              <CheckCircle className="w-3 h-3" /> Use this provider
            </button>
          )}
        </div>

        <div className="mt-4 grid grid-cols-1 md:grid-cols-3 gap-3">
          <div className="md:col-span-2">
            <label className="block text-xs font-medium text-neutral-700 dark:text-neutral-300 mb-1">Endpoint</label>
            {provider.editable_endpoint ? (
              <input value={form.base_url} placeholder="https://litellm.example.lan:4000"
                onChange={(e) => setForm({ ...form, base_url: e.target.value })} className={INPUT} />
            ) : (
              <code className="block text-xs font-mono px-2 py-2 rounded bg-neutral-100 dark:bg-neutral-900 text-neutral-700 dark:text-neutral-300">
                {provider.base_url}
              </code>
            )}
          </div>
          <div>
            <label className="block text-xs font-medium text-neutral-700 dark:text-neutral-300 mb-1">Key sent as</label>
            {provider.editable_endpoint ? (
              <select value={form.auth_type} onChange={(e) => setForm({ ...form, auth_type: e.target.value })} className={INPUT}>
                <option value="bearer">Authorization: Bearer</option>
                <option value="x-api-key">x-api-key</option>
              </select>
            ) : (
              <code className="block text-xs font-mono px-2 py-2 rounded bg-neutral-100 dark:bg-neutral-900 text-neutral-700 dark:text-neutral-300">
                {provider.auth_type === 'x-api-key' ? 'x-api-key' : 'Authorization: Bearer'}
              </code>
            )}
          </div>
        </div>

        <div className="mt-3">
          <label className="block text-xs font-medium text-neutral-700 dark:text-neutral-300 mb-1">API key</label>
          <div className="flex gap-2">
            <input
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={provider.has_key
                ? 'A key is saved. Paste a new one to replace it'
                : 'Paste your API key'}
              className={INPUT}
            />
            <button onClick={saveKey} disabled={busy === 'key' || !apiKey.trim()} className={BUTTON}>
              <Save className="w-3 h-3" /> Save
            </button>
            {provider.has_key && (
              <button onClick={deleteKey} disabled={busy === 'key'} className={BUTTON_GHOST} title="Remove the saved key">
                <Trash2 className="w-3 h-3" />
              </button>
            )}
          </div>
          <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-1 flex items-center gap-1">
            <Shield className="w-3 h-3" /> Write-only: once saved, the key is encrypted and never displayed or sent back.
            {provider.key_updated_at && ` Saved on ${new Date(provider.key_updated_at).toLocaleString()}.`}
          </p>
        </div>
        <Message message={messages.provider} />
      </div>

      {/* Models */}
      <div className={CARD}>
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Models</h3>
          <button onClick={() => loadModels()} disabled={!provider.has_key || loadingModels} className={BUTTON_GHOST}
            title={provider.has_key ? 'Load the list from the provider' : 'Save a key first'}>
            <RefreshCw className={`w-3 h-3 ${loadingModels ? 'animate-spin' : ''}`} />
            {models.length ? `${models.length} models` : 'Load models'}
          </button>
        </div>
        <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-0.5 mb-3">
          Use the ids as {provider.label} spells them. Agents may only use the agents and retest models;
          any other model is refused by the gateway.
        </p>
        <datalist id={datalistId}>
          {models.map((m) => <option key={m.id} value={m.id}>{m.display_name}</option>)}
        </datalist>
        <div className="space-y-3">
          {MODEL_ROLES.map((role) => {
            const value = form[role.key];
            const saved = provider[role.key];
            const price = saved && value === saved ? provider.model_prices?.[saved] : null;
            return (
              <div key={role.key}>
                <div className="flex items-center gap-2 mb-1">
                  <label className="text-xs font-medium text-neutral-700 dark:text-neutral-300">{role.label}</label>
                  {value && !isClaudeModel(value) && <Badge variant="warning" size="sm">experimental</Badge>}
                  <span className="text-xs text-neutral-400">{role.help}</span>
                </div>
                <input list={datalistId} value={value} spellCheck={false}
                  placeholder={provider.kind === 'openrouter' ? 'anthropic/claude-sonnet-5.5' : 'claude-sonnet-5-5'}
                  onChange={(e) => setForm({ ...form, [role.key]: e.target.value })} className={`${INPUT} font-mono`} />
                {price && <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-1">{formatPrice(price)}</p>}
              </div>
            );
          })}
        </div>

        {pricedModels.some(needsManualPrice) && (
          <div className="mt-4 p-3 rounded-lg bg-neutral-50 dark:bg-neutral-900/40 border border-neutral-200 dark:border-neutral-700">
            <p className="text-xs text-neutral-600 dark:text-neutral-400 mb-2">
              No automatic price for these models. Enter the provider&apos;s price in $ per million tokens to count
              them against the dollar budget; without a price, their tokens count against the token cap.
            </p>
            {[...new Set(pricedModels.filter(needsManualPrice))].map((model) => {
              const p = form.manual_prices[model] || { input: '', output: '' };
              const setPrice = (field, v) => setForm({
                ...form, manual_prices: { ...form.manual_prices, [model]: { ...p, [field]: v } },
              });
              return (
                <div key={model} className="flex flex-wrap items-center gap-2 mt-1">
                  <code className="text-xs font-mono w-56 truncate text-neutral-700 dark:text-neutral-300" title={model}>{model}</code>
                  <input type="number" min="0" step="0.01" value={p.input} placeholder="input"
                    onChange={(e) => setPrice('input', e.target.value)} className={`${FIELD} w-28`} />
                  <input type="number" min="0" step="0.01" value={p.output} placeholder="output"
                    onChange={(e) => setPrice('output', e.target.value)} className={`${FIELD} w-28`} />
                  <span className="text-xs text-neutral-500">$/MTok</span>
                </div>
              );
            })}
          </div>
        )}

        <div className="flex justify-end mt-3">
          <button onClick={saveModels} disabled={busy === 'models'} className={BUTTON}>
            <Save className="w-3 h-3" /> {busy === 'models' ? 'Saving' : 'Save models'}
          </button>
        </div>
        <Message message={messages.models} />
      </div>

      {/* Compatibility test */}
      <div className={CARD}>
        <div className="flex items-center justify-between gap-3">
          <div>
            <h3 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Compatibility test</h3>
            <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-0.5">
              Sends a streamed message that must call a tool, counts tokens and reads the model list, with the
              saved key. Costs a fraction of a cent.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <select value={testModel} onChange={(e) => setTestModel(e.target.value)} className={`${FIELD} text-xs`}
              disabled={testing}>
              <option value="">Agents model{provider.agent_model ? ` (${provider.agent_model})` : ''}</option>
              {[provider.retest_model, provider.assistant_model].filter((m) => m && m !== provider.agent_model)
                .filter((m, i, all) => all.indexOf(m) === i)
                .map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
            <button onClick={runTest} disabled={testing || !provider.has_key || !provider.agent_model || modelsDirty}
              className={BUTTON} title={modelsDirty ? 'Save the models first' : ''}>
              {testing ? <RefreshCw className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />}
              {testing ? 'Testing' : 'Test'}
            </button>
          </div>
        </div>
        <TestBadges result={savedTest} />
        <Message message={messages.test} />
      </div>

      {/* Budget */}
      <div className={CARD}>
        <h3 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">Budget per assessment</h3>
        <p className="text-xs text-neutral-500 dark:text-neutral-400 mt-0.5 mb-3">
          A hard cap enforced by the gateway. Once an assessment reaches it, its next model call is refused with a
          clear error; the call in progress finishes.
        </p>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div>
            <label className="block text-xs font-medium text-neutral-700 dark:text-neutral-300 mb-1">Dollar budget</label>
            <div className="flex items-center gap-2">
              <span className="text-sm text-neutral-500">$</span>
              <input type="number" min="0" step="0.5" value={budget.usd}
                onChange={(e) => setBudget({ ...budget, usd: e.target.value })} className={INPUT} />
            </div>
          </div>
          <div>
            <label className="block text-xs font-medium text-neutral-700 dark:text-neutral-300 mb-1">
              Token cap when the price is unknown
            </label>
            <input type="number" min="0" step="1000000" value={budget.tokens}
              onChange={(e) => setBudget({ ...budget, tokens: e.target.value })} className={INPUT} />
          </div>
        </div>
        <div className="flex justify-end mt-3">
          <button onClick={saveBudget} disabled={busy === 'budget'} className={BUTTON}>
            <Save className="w-3 h-3" /> Save
          </button>
        </div>
        <Message message={messages.budget} />
      </div>

      {/* Usage */}
      <div className={CARD}>
        <h3 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100 mb-3">Usage</h3>
        {usage.length === 0 ? (
          <p className="text-xs text-neutral-500 dark:text-neutral-400">No model calls yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-neutral-500 dark:text-neutral-400 border-b border-neutral-200 dark:border-neutral-700">
                  <th className="py-1.5 pr-3 font-medium">Assessment</th>
                  <th className="py-1.5 pr-3 font-medium text-right">Calls</th>
                  <th className="py-1.5 pr-3 font-medium text-right">Spent</th>
                  <th className="py-1.5 pr-3 font-medium text-right">Budget</th>
                  <th className="py-1.5 pr-3 font-medium text-right">Unpriced tokens</th>
                  <th className="py-1.5 font-medium">Last call</th>
                </tr>
              </thead>
              <tbody>
                {usage.map((u) => {
                  const over = u.budget_usd !== null && u.spent_usd >= u.budget_usd;
                  return (
                    <tr key={`${u.assessment_id}-${u.source}`} className="border-b border-neutral-100 dark:border-neutral-700/50 text-neutral-700 dark:text-neutral-300">
                      <td className="py-1.5 pr-3">
                        {u.source === 'test' ? <span className="italic">Compatibility tests</span> : (u.assessment_name || 'Deleted assessment')}
                      </td>
                      <td className="py-1.5 pr-3 text-right">{u.calls}{u.refused ? ` (+${u.refused} refused)` : ''}</td>
                      <td className={`py-1.5 pr-3 text-right ${over ? 'text-red-600 dark:text-red-400 font-medium' : ''}`}>{formatUsd(u.spent_usd)}</td>
                      <td className="py-1.5 pr-3 text-right">{u.budget_usd !== null ? formatUsd(u.budget_usd) : '—'}</td>
                      <td className="py-1.5 pr-3 text-right">{u.unpriced_tokens ? u.unpriced_tokens.toLocaleString() : '—'}</td>
                      <td className="py-1.5">{u.last_call_at ? new Date(u.last_call_at).toLocaleString() : '—'}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

export default AiSettingsSection;
